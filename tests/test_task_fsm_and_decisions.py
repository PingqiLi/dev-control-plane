"""Tests for authoritative Task Lifecycle FSM, block_kind/blocked_since, decision actions, and API/UI wiring."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from dcp.core import (
    ConflictError,
    ProjectSpec,
    StateDB,
    TaskSpec,
    ValidationError,
)
from dcp.executors import WorkspaceManager
from dcp.core.tasks import (
    BLOCK_KINDS,
    DECISION_ACTIONS,
    ESCALATION_KINDS,
    TASK_FSM_BY_NAME,
    TASK_FSM_TRANSITIONS,
    TASK_STATES,
    allowed_ui_actions_for_state,
    can_transition,
    compute_goal_blocked_heads,
    get_blocked_since,
    get_effective_block_kind,
    get_escalation_kind,
    normalize_block_kind,
)
from dcp.core.tasks.fsm import compute_goal_blocked_summary
from dcp.server import ControlPlaneApp
from test_pre_land_shadow_review import candidate


def _make_app(tmp_path: Path) -> ControlPlaneApp:
    db = StateDB(tmp_path / "state.sqlite3")
    app = ControlPlaneApp(db, workspaces=WorkspaceManager(tmp_path / "ws"))
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="github",
            host="github.com",
            repository_id="1",
            repository_slug="owner/demo",
            default_branch="main",
            adapter="generic.v1",
            config={"delivery_mode": "local_main", "patrol": {"enabled": True}},
        )
    )
    return app


def _post(app: ControlPlaneApp, path: str, body: dict[str, Any] | None = None):
    raw = json.dumps(body or {}).encode("utf-8")
    return app.dispatch("POST", path, raw_body=raw, headers={"Content-Type": "application/json"})


def _get(app: ControlPlaneApp, path: str):
    return app.dispatch("GET", path)


def test_fsm_contract_states_and_routes_align_with_db_and_server(tmp_path: Path) -> None:
    app = _make_app(tmp_path)

    # Every declared state in TASK_STATES is accepted by DB schema; transitions only cite canonical states
    for spec in TASK_FSM_TRANSITIONS:
        assert set(spec.from_states).issubset(TASK_STATES), f"{spec.name} invalid from_states"
        assert set(spec.to_states).issubset(TASK_STATES), f"{spec.name} invalid to_states"
        if spec.api_endpoint:
            method, path_tmpl = spec.api_endpoint.split(" ", 1)
            sample = path_tmpl.replace("{pid}", "demo").replace("{tid}", "T-1")
            assert any(
                r.method == method and r.pattern.match(sample) for r in app._routes
            ), f"FSM api_endpoint missing in app._routes: {spec.api_endpoint}"
        if spec.ui_endpoint:
            method, path_tmpl = spec.ui_endpoint.split(" ", 1)
            sample = path_tmpl.replace("{pid}", "demo").replace("{tid}", "T-1")
            assert any(
                r.method == method and r.pattern.match(sample) for r in app._routes
            ), f"FSM ui_endpoint missing in app._routes: {spec.ui_endpoint}"

    # Verify helper checks across key states
    assert can_transition("block", "ready")
    assert can_transition("block", "claimed")
    assert not can_transition("block", "escalated")
    assert not can_transition("block", "done")
    assert can_transition("escalate", "blocked")
    assert can_transition("escalate", "claimed")
    assert not can_transition("escalate", "done")
    assert not can_transition("escalate", "cancelled")
    assert "escalate" in allowed_ui_actions_for_state("blocked")
    assert "unblock" in allowed_ui_actions_for_state("blocked")
    assert allowed_ui_actions_for_state("done") == ("reopen",)
    assert set(BLOCK_KINDS) == {"external_wait", "parked"}
    assert "approve_and_unblock" in DECISION_ACTIONS
    assert "cancel_task" in DECISION_ACTIONS
    assert set(ESCALATION_KINDS) == {
        "human_decision",
        "human_signoff",
        "rework_arbitration",
        "retry_exhausted",
    }
    assert "escalate" in TASK_FSM_BY_NAME


def test_path_observation_is_only_an_advisory_action_for_active_authors():
    spec = TASK_FSM_BY_NAME["observe_paths"]
    assert spec.api_endpoint == "POST /v1/projects/{pid}/tasks/{tid}/path-observations"
    assert spec.from_states == spec.to_states == ("claimed",)
    assert not spec.mutates_state and not spec.may_notify_operator
    assert spec.actors == ("agent_cli",) and spec.cli_subcommand == "context"
    for state in TASK_STATES:
        assert can_transition(spec.name, state) is (state == "claimed")
        assert spec.name not in allowed_ui_actions_for_state(state)


def test_block_kind_validation_and_stable_blocked_since_across_edits(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    t0 = 1_700_000_000.0

    # Reject hiding decision requests inside blocked state
    with pytest.raises(ValidationError, match="dcp task escalate"):
        normalize_block_kind("decision_needed")

    resp_bad = _post(
        app,
        "/v1/projects/demo/tasks",
        {"task_id": "T-BAD", "title": "Bad", "blocked_reason": "need approval", "block_kind": "decision_needed"},
    )
    assert resp_bad.status == 400
    assert "escalate" in resp_bad.body["message"]

    # Add atomically parked task
    parked = app.tasks.add_task(
        "demo",
        TaskSpec(task_id="T-PARK", title="Deferred roadmap item"),
        blocked_reason="Deferred until later milestone",
        block_kind="parked",
        now=t0,
    )
    assert parked.state == "blocked"
    assert get_effective_block_kind(parked.context) == "parked"
    assert get_blocked_since(parked) == pytest.approx(t0)

    # Normal block defaults to external_wait and records blocked_since
    app.tasks.add_task("demo", TaskSpec(task_id="T-EXT", title="Needs external window"), now=t0)
    blk = app.tasks.block_task("demo", "T-EXT", reason="Waiting maintenance window", now=t0 + 100.0)
    assert get_effective_block_kind(blk.context) == "external_wait"
    assert get_blocked_since(blk) == pytest.approx(t0 + 100.0)

    # Editing description/title or appending worklog notes MUST NOT reset blocked_since
    upd, _, _ = app.tasks.update_task(
        "demo",
        "T-EXT",
        description="Expanded operational notes",
        reason="Clarify external dependency",
        now=t0 + 5000.0,
    )
    assert upd.updated_at == pytest.approx(t0 + 5000.0)
    assert get_blocked_since(upd) == pytest.approx(t0 + 100.0)

    app.tasks.append_task_note("demo", "T-EXT", text="Still waiting", now=t0 + 9000.0)
    after_note = app.tasks.get("demo", "T-EXT")
    assert after_note.updated_at == pytest.approx(t0 + 9000.0)
    assert get_blocked_since(after_note) == pytest.approx(t0 + 100.0)

    # Legacy blocked row without blocked_since gets backfilled to prior updated_at before advancing updated_at
    app.tasks.add_task("demo", TaskSpec(task_id="T-LEG", title="Legacy blocked"), now=t0)
    app.tasks.block_task("demo", "T-LEG", reason="legacy wait", now=t0 + 200.0)
    with app.db.write() as conn:
        raw_ctx = json.loads(
            conn.execute(
                "SELECT context_json FROM tasks WHERE project_id='demo' AND task_id='T-LEG'"
            ).fetchone()["context_json"]
        )
        raw_ctx.pop("blocked_since", None)
        conn.execute(
            "UPDATE tasks SET context_json = ? WHERE project_id='demo' AND task_id='T-LEG'",
            (json.dumps(raw_ctx),),
        )
    app.tasks.update_task("demo", "T-LEG", title="Legacy blocked edited", reason="edit", now=t0 + 8000.0)
    leg_after = app.tasks.get("demo", "T-LEG")
    assert get_blocked_since(leg_after) == pytest.approx(t0 + 200.0)

    # Unblocking clears block_kind & blocked_since
    unb = app.tasks.unblock_task("demo", "T-EXT", note="Window opened", now=t0 + 10000.0)
    assert unb.state == "ready"
    assert "block_kind" not in unb.context
    assert "blocked_since" not in unb.context


def test_escalate_and_decision_actions_approve_unblock_cancel_and_keep_plan(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    t0 = 1_700_000_000.0

    # 1. Claimed task escalated with claim_token fence and structured options -> settled via approve_and_unblock
    app.tasks.add_task("demo", TaskSpec(task_id="T-1", title="Need auth for isolated clone", owned_paths=("a.py",)), now=t0)
    claimed = app.tasks.claim_task("demo", "T-1", owner_thread="w1", harness="codex", now=t0 + 10)
    bad_esc = _post(
        app,
        "/v1/projects/demo/tasks/T-1/escalate",
        {"reason": "need auth", "claim_token": "wrong-token"},
    )
    assert bad_esc.status == 409

    # Reject spoofing server-managed escalation_kind
    spoof = _post(
        app,
        "/v1/projects/demo/tasks/T-1/escalate",
        {"reason": "spoof", "escalation_kind": "human_signoff"},
    )
    assert spoof.status == 400

    ok_esc = _post(
        app,
        "/v1/projects/demo/tasks/T-1/escalate",
        {
            "reason": "Need owner authorization to run isolated cold start",
            "claim_token": claimed.claim_token,
            "questions": [
                {
                    "id": "q_auth",
                    "question": "Authorize isolated clone cold start?",
                    "options": [
                        {
                            "id": "opt_go",
                            "label": "Approve & unblock",
                            "detail": "Run isolated clone cold start strictly read-only on source.",
                            "action": "approve_and_unblock",
                            "recommended": True,
                        },
                        {
                            "id": "opt_cancel",
                            "label": "Cancel task",
                            "detail": "Abandon this approach.",
                            "action": "cancel_task",
                            "recommended": False,
                        },
                    ],
                }
            ],
        },
    )
    assert ok_esc.status == 200
    esc_task = ok_esc.body["task"]
    assert esc_task["state"] == "escalated"
    assert get_escalation_kind(esc_task["context"]) == "human_decision"
    did = esc_task["context"]["decision_id"]
    assert did
    assert app.tasks.active_leases("demo") == []

    # Author context surfaces escalation fields cleanly
    ctx_pkt = app.tasks.build_task_context("demo", "T-1")
    assert ctx_pkt["escalation_kind"] == "human_decision"
    assert ctx_pkt["decision_id"] == did

    # Option selection auto-promotes approve_and_unblock
    dec_res = _post(
        app,
        "/v1/projects/demo/tasks/T-1/decision",
        {
            "decision_id": did,
            "answers": [{"question_id": "q_auth", "option_id": "opt_go", "selected": ["Approve & unblock"]}],
            "note": "Approved on isolated clone",
        },
    )
    assert dec_res.status == 200
    settled = dec_res.body["task"]
    assert settled["state"] == "ready"
    assert settled["context"]["rework_priority"] is False
    assert settled["context"]["human_decisions"][-1]["action"] == "approve_and_unblock"

    # Stale decision_id replay is rejected with 409
    stale_res = _post(
        app,
        "/v1/projects/demo/tasks/T-1/decision",
        {"decision_id": did, "action": "approve_and_unblock"},
    )
    assert stale_res.status == 409

    # 2. cancel_task via decision cancels task and unconsolidates children
    app.tasks.add_task("demo", TaskSpec(task_id="T-UMB", title="Umbrella"), now=t0)
    app.tasks.add_task("demo", TaskSpec(task_id="T-CH", title="Child"), now=t0)
    app.tasks.block_task("demo", "T-CH", reason="consolidated_into:T-UMB", now=t0 + 1)
    app.tasks.update_task_context("demo", "T-CH", {"consolidated_into": "T-UMB"})
    app.tasks.update_task_context("demo", "T-UMB", {"consolidated_children": ["T-CH"]})
    esc_umb = app.tasks.escalate_task("demo", "T-UMB", reason="Abandon failed intent?", now=t0 + 2)
    cancel_res = _post(
        app,
        "/v1/projects/demo/tasks/T-UMB/decision",
        {
            "decision_id": esc_umb.context["decision_id"],
            "action": "cancel_task",
            "note": "Abandon faulted intent and start fresh",
        },
    )
    assert cancel_res.status == 200
    assert cancel_res.body["task"]["state"] == "cancelled"
    assert app.tasks.get("demo", "T-CH").state == "ready"

    # 3. Escalating a blocked task and choosing keep_current_plan preserves block_kind & blocked_since
    app.tasks.add_task("demo", TaskSpec(task_id="T-BLK", title="Blocked task"), now=t0)
    app.tasks.block_task("demo", "T-BLK", reason="Wait window", block_kind="external_wait", now=t0 + 50)
    esc_blk = app.tasks.escalate_task("demo", "T-BLK", reason="Check blocker", now=t0 + 300)
    kept = app.tasks.submit_decision(
        "demo",
        "T-BLK",
        action="keep_current_plan",
        expected_decision_id=esc_blk.context["decision_id"],
        now=t0 + 350,
    )
    assert kept.state == "blocked"
    assert get_effective_block_kind(kept.context) == "external_wait"
    assert get_blocked_since(kept) == pytest.approx(t0 + 50)

    # 4. block_and_release_lease supports defer_seconds & block_kind='parked'
    esc_p = app.tasks.escalate_task("demo", "T-BLK", reason="Park or run?", now=t0 + 400)
    park_res = _post(
        app,
        "/v1/projects/demo/tasks/T-BLK/decision",
        {
            "decision_id": esc_p.context["decision_id"],
            "action": "block_and_release_lease",
            "block_kind": "parked",
            "defer_seconds": 3600,
            "note": "Park until next cycle",
        },
    )
    assert park_res.status == 200
    assert park_res.body["task"]["state"] == "blocked"
    assert get_effective_block_kind(park_res.body["task"]["context"]) == "parked"
    assert park_res.body["task"]["defer_until"] is not None

    # 5. Unknown decision action rejected cleanly
    bad_act = _post(app, "/v1/projects/demo/tasks/T-1/decision", {"action": "totally_invalid"})
    assert bad_act.status == 400


def test_ui_routes_escalate_unblock_patrol_events_and_guide_contract(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec(task_id="T-UI", title="UI FSM task"))

    # UI block with block_kind
    r_blk = _post(
        app,
        "/ui/api/projects/demo/tasks/T-UI/block",
        {"reason": "Waiting external approval", "block_kind": "external_wait"},
    )
    assert r_blk.status == 200
    assert "context" not in r_blk.body["task"]
    assert app.tasks.get("demo", "T-UI").context["block_kind"] == "external_wait"

    # UI escalate works via dedicated route and records patrol event
    seq_before_esc = app.db.get_patrol_event_seq("demo")
    r_esc = _post(
        app,
        "/ui/api/projects/demo/tasks/T-UI/escalate",
        {"reason": "Need explicit operator decision"},
    )
    assert r_esc.status == 200
    assert r_esc.body["task"]["state"] == "escalated"
    assert app.db.get_patrol_event_seq("demo") > seq_before_esc

    # Re-block and unblock via UI -> MUST record task_unblocked patrol event
    app.tasks.requeue_task("demo", "T-UI")
    app.tasks.block_task("demo", "T-UI", reason="Temp block")
    seq_before_unb = app.db.get_patrol_event_seq("demo")
    r_unb = _post(app, "/ui/api/projects/demo/tasks/T-UI/unblock", {"note": "Cleared by operator"})
    assert r_unb.status == 200
    assert r_unb.body["task"]["state"] == "ready"
    assert app.db.get_patrol_event_seq("demo") > seq_before_unb

    # dcp guide includes new FSM commands and explicit escalate vs block guidance
    guide = _get(app, "/v1/projects/demo/guide")
    assert guide.status == 200
    for key in ("escalate", "block", "unblock", "evidence_wait", "rebuttal", "decision"):
        assert key in guide.body["commands"]
    assert "dcp task escalate" in guide.body["markdown"]
    assert "external_wait" in guide.body["markdown"]


@pytest.mark.parametrize("goal_count", [12, 25])
def test_goal_blocked_summary_counts_shared_successors_before_sampling(goal_count: int) -> None:
    goal_ids = {f"G-{i}" for i in range(goal_count)}
    tasks = [
        {"task_id": "A", "state": "blocked"},
        {"task_id": "B", "state": "blocked"},
        *({"task_id": tid, "state": "pending", "depends_on": ["A", "B"]} for tid in goal_ids),
        {"task_id": "C", "state": "cancelled", "depends_on": ["A"]},
    ]
    summary = compute_goal_blocked_summary(iter(tasks), goal_task_ids=goal_ids, now=42)
    assert summary["unique_downstream_count"] == summary["unique_goal_count"] == goal_count
    heads = summary["heads"]
    assert [h["task_id"] for h in heads] == ["A", "B"]
    assert heads == compute_goal_blocked_heads(tasks, goal_task_ids=goal_ids, now=42)
    for head in heads:
        assert head["downstream_count"] == head["affected_goal_count"] == goal_count
        assert head["downstream_task_ids"] == sorted(goal_ids)[:20]
        assert head["affected_goal_task_ids"] == sorted(goal_ids)[:10]

    tasks.extend([
        {"task_id": "A-only", "state": "pending", "depends_on": ["A"]},
        {"task_id": "B-only", "state": "pending", "depends_on": ["B"]},
    ])
    with_goal_head = compute_goal_blocked_summary(tasks, goal_task_ids=goal_ids | {"A", "B-only", "C"})
    assert with_goal_head["unique_downstream_count"] == goal_count + 2
    assert with_goal_head["unique_goal_count"] == goal_count + 2


def test_compute_goal_blocked_heads_isolates_minimal_root_causes_without_parked_noise(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    t0 = 1_700_000_000.0
    now = t0 + 7200.0

    # 3 independent goal-blocking chains + noise (parked, future-deferred, non-goal blocked)
    tasks_to_add = [
        ("G-FINAL", [], "goal"),
        # Chain 1: C1-HEAD (blocked) -> C1-MID (blocked) -> G-FINAL
        ("C1-HEAD", [], "goal"),
        ("C1-MID", ["C1-HEAD"], "goal"),
        # Chain 2: C2-HEAD (blocked) -> C2-PENDING (pending) -> G-FINAL
        ("C2-HEAD", [], "goal"),
        ("C2-PENDING", ["C2-HEAD"], "goal"),
        # Chain 3: C3-HEAD (blocked, direct goal)
        ("C3-HEAD", [], "goal"),
        # Noise 1: parked goal task (must NOT alert)
        ("NOISE-PARKED", [], "goal"),
        # Noise 2: future deferred goal task (must NOT alert yet)
        ("NOISE-DEFERRED", [], "goal"),
        # Noise 3: non-goal blocked task (must NOT alert)
        ("NOISE-OTHER", [], "other"),
    ]
    for tid, deps, track in tasks_to_add:
        app.tasks.add_task("demo", TaskSpec(task_id=tid, title=tid, depends_on=tuple(deps)), now=t0)
        app.tasks.update_task_context("demo", tid, {"goal_alignment": {"track": track}}, now=t0)
    app.tasks.update_task("demo", "G-FINAL", depends_on=["C1-MID", "C2-PENDING", "C3-HEAD"], now=t0)

    app.tasks.block_task("demo", "C1-HEAD", reason="Chain 1 root", block_kind="external_wait", now=t0 + 10)
    app.tasks.block_task("demo", "C1-MID", reason="Chain 1 child blocked on head", block_kind="external_wait", now=t0 + 20)
    app.tasks.block_task("demo", "C2-HEAD", reason="Chain 2 root", block_kind="external_wait", now=t0 + 30)
    app.tasks.block_task("demo", "C3-HEAD", reason="Chain 3 root", block_kind="external_wait", now=t0 + 40)
    app.tasks.block_task("demo", "NOISE-PARKED", reason="Future roadmap", block_kind="parked", now=t0 + 50)
    app.tasks.block_task(
        "demo",
        "NOISE-DEFERRED",
        reason="Wait until tomorrow",
        block_kind="external_wait",
        defer_until=now + 86400.0,
        now=t0 + 60,
    )
    app.tasks.block_task("demo", "NOISE-OTHER", reason="Non-goal external wait", block_kind="external_wait", now=t0 + 70)

    heads = compute_goal_blocked_heads(app.tasks.list_tasks("demo"), now=now)
    head_ids = {h["task_id"] for h in heads}
    assert head_ids == {"C1-HEAD", "C2-HEAD", "C3-HEAD"}

    by_id = {h["task_id"]: h for h in heads}
    assert by_id["C1-HEAD"]["downstream_count"] == 2  # C1-MID + G-FINAL
    assert "G-FINAL" in by_id["C1-HEAD"]["affected_goal_task_ids"]
    assert by_id["C2-HEAD"]["downstream_count"] == 2  # C2-PENDING + G-FINAL
    assert by_id["C3-HEAD"]["downstream_count"] == 1  # G-FINAL
    assert by_id["C1-HEAD"]["blocked_duration_seconds"] == pytest.approx(now - (t0 + 10))

    # Also verify UI board renders cleanly with goal_blocked_heads populated without errors
    board_resp = _get(app, "/ui/projects/demo")
    assert board_resp.status == 200


@pytest.mark.parametrize("state", ["done", "cancelled"])
@pytest.mark.parametrize("action", ["approve_and_unblock", "cancel_task"])
def test_terminal_decision_requires_explicit_requeue(tmp_path, state, action):
    app = _make_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec("T", "Terminal task"))
    if state == "done":
        app.tasks.complete_task("demo", "T")
    else:
        app.tasks.cancel_task("demo", "T")
    before = app.tasks.get("demo", "T")
    assert not can_transition("submit_decision", state)
    for decision_id in (None, "old-decision"):
        with pytest.raises(ConflictError, match=state):
            app.tasks.submit_decision("demo", "T", action=action, expected_decision_id=decision_id)
        body = {"action": action}
        if decision_id:
            body["decision_id"] = decision_id
        response = _post(app, "/v1/projects/demo/tasks/T/decision", body)
        assert response.status == 409 and state in response.body["message"]
        assert app.tasks.get("demo", "T") == before


def test_dependency_transitions_use_the_callers_transaction(tmp_path, monkeypatch):
    app = _make_app(tmp_path)
    board = app.tasks
    board.add_task("demo", TaskSpec("parent", "Parent"), now=1)
    board.add_task("demo", TaskSpec("child", "Child", depends_on=("parent",)), now=1)
    transition = board.transition_internal
    calls = []

    def record(pid, tid, source, target, *, conn, now):
        assert conn.in_transaction
        calls.append((tid, source, target))
        transition(pid, tid, source, target, conn=conn, now=now)

    monkeypatch.setattr(board, "transition_internal", record)
    with pytest.raises(RuntimeError, match="abort"):
        with app.db.write() as conn:
            conn.execute("UPDATE tasks SET state = 'done' WHERE task_id = 'parent'")
            assert board._unblock_dependents(conn, "demo", 2) == ["child"]
            child = board.get("demo", "child", conn=conn)
            assert (child.state, child.updated_at) == ("ready", 2)
            conn.execute("UPDATE tasks SET state = 'ready' WHERE task_id = 'parent'")
            assert board._demote_unsatisfied_ready_tasks(conn, "demo", 3) == ["child"]
            assert board.get("demo", "child", conn=conn).updated_at == 3
            with pytest.raises(ConflictError):
                transition("demo", "child", "ready", "pending", conn=conn)
            with pytest.raises(ConflictError):
                transition("demo", "child", "pending", "done", conn=conn)
            raise RuntimeError("abort")
    assert calls == [("child", "pending", "ready"), ("child", "ready", "pending")]
    child = board.get("demo", "child")
    assert (child.state, child.updated_at) == ("pending", 1)


def test_pre_land_rejection_restores_verifying_claim_in_feedback_transaction(candidate, monkeypatch):
    from dcp.server import worker
    from test_pre_land_shadow_review import run, submit

    app, spec, _, _, _, head = candidate
    spec.config["review"]["pre_land"] = {"mode": "gated"}
    app.projects.update_config(spec)
    claim = app.tasks.claim_task("demo", "T", owner_thread="author", harness="codex")
    with app.db.write() as conn:
        conn.execute("UPDATE tasks SET state='verifying' WHERE task_id='T'")
    monkeypatch.setattr(worker, "run_pre_land_candidate_review", lambda **kw: {
        "verdict": "reject", "findings": [{"severity": "major", "detail": "missing check", "location": "last.txt:1"}],
    })
    transition = app.tasks.transition_internal
    calls = []

    def record(pid, tid, source, target, *, conn, now):
        task = app.tasks.get(pid, tid, conn=conn)
        calls.append((source, target, task.context["review_feedback"]["verdict"]))
        transition(pid, tid, source, target, conn=conn, now=now)

    monkeypatch.setattr(app.tasks, "transition_internal", record)
    op = run(app, submit(app, head, task_id="T"))
    assert op.error == "pre_land_review_rejected"
    assert calls == [("verifying", "claimed", "reject")]
    task = app.tasks.get("demo", "T")
    assert (task.state, task.claim_token) == ("claimed", claim.claim_token)
