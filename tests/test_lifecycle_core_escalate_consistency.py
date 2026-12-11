"""TaskBoard invariants across escalation, lease expiry and operator settlement."""

import pytest

from dcp.core import (
    ConflictError, ProjectRegistry, ProjectSpec, StaleClaimError, StateDB, TaskBoard, TaskSpec, ValidationError,
)
from dcp.core.tasks.fsm import (
    OPERATOR_PRIVILEGED_DECISION_ACTIONS,
    OPTION_PROMOTABLE_DECISION_ACTIONS,
    SAFE_ESCALATION_OPTION_ACTIONS,
    get_escalation_kind,
)
from dcp.core.tasks.leases import DEFAULT_LEASE_SECONDS


@pytest.fixture
def board(tmp_path):
    db = StateDB(tmp_path / "state.db")
    config = {"review": {"pre_land": {"mode": "gated"}}}
    ProjectRegistry(db).register(ProjectSpec("demo", "local", "local", "demo", "local/demo", "main", "generic.v1", config))
    board = TaskBoard(db)
    board.add_task("demo", TaskSpec("task", "Task", owned_paths=("src/original",), max_auto_retries=1), now=90)
    return board


def claim(board, lease_seconds=10):
    return board.claim_task("demo", "task", owner_thread="worker", harness="codex", now=100, lease_seconds=lease_seconds)


def escalate(board, **kwargs):
    return board.escalate_task("demo", "task", reason="Review requested", **kwargs)


def test_reescalate_preserves_original_claim_snapshot_across_heartbeats(board):
    original = claim(board)
    first = escalate(board, preserve_claim=True, now=101)
    with pytest.raises(StaleClaimError):
        board.heartbeat_task("demo", "task", claim_token="other", now=102)
    assert board.get("demo", "task") == first
    renewed = board.heartbeat_task("demo", "task", claim_token=original.claim_token, lease_seconds=20, now=102)
    assert renewed.context == {**first.context, "last_heartbeat_at": 102}
    second = escalate(board, preserve_claim=True, now=104)
    assert second.context["pre_escalation_snapshot"] == first.context["pre_escalation_snapshot"]
    assert second.context["decision_id"] != first.context["decision_id"]
    assert second.state == "escalated" and second.claim_lease_until == 122
    restored = board.submit_decision("demo", "task", action="keep_current_plan", now=121)
    assert (restored.state, restored.claim_token, restored.claim_lease_until) == ("claimed", original.claim_token, 122)


def test_reescalate_releases_claim_and_invalidates_token(board):
    original = claim(board)
    escalate(board, preserve_claim=True, now=101)
    second = escalate(board, preserve_claim=False, now=102)
    assert second.context["pre_escalation_snapshot"]["preserve_claim"] is False
    assert second.owner_thread is second.claim_token is second.claim_lease_until is None
    assert board.active_leases("demo") == []
    with pytest.raises(StaleClaimError):
        board.heartbeat_task("demo", "task", claim_token=original.claim_token, now=103)
    assert board.submit_decision("demo", "task", action="keep_current_plan", now=104).state == "ready"


@pytest.mark.parametrize(("flag", "owner"), [(False, "worker"), (1, "worker"), (True, None)])
def test_heartbeat_requires_both_preservation_flag_and_owner(board, flag, owner):
    original = claim(board)
    escalate(board, preserve_claim=True)
    with board.db.write() as conn:
        conn.execute("UPDATE tasks SET owner_thread=? WHERE project_id='demo' AND task_id='task'", (owner,))
    card = board.update_task_context("demo", "task", {
        "pre_escalation_snapshot": {"state": "claimed", "preserve_claim": flag},
    })
    with pytest.raises(StaleClaimError):
        board.heartbeat_task("demo", "task", claim_token=original.claim_token)
    assert board.get("demo", "task") == card


@pytest.mark.parametrize("lease_seconds", [None, 9, 10])
def test_keep_extends_missing_or_expired_lease_at_settlement(board, lease_seconds):
    original = claim(board, lease_seconds)
    escalate(board, preserve_claim=True, now=101)
    restored = board.submit_decision("demo", "task", action="keep_current_plan", now=110)
    assert (restored.state, restored.claim_token) == ("claimed", original.claim_token)
    assert restored.claim_lease_until == 110 + DEFAULT_LEASE_SECONDS
    assert board.expire_task_leases(now=111) == []


def test_edit_reserved_paths_revalidates_and_rolls_back_conflicts(board):
    claim(board)
    escalate(board, preserve_claim=True)
    board.add_task("demo", TaskSpec("other", "Other", owned_paths=("src/other",)))
    board.claim_task("demo", "other", owner_thread="peer", harness="codex")
    board.update_task("demo", "task", owned_paths=["src/new"])
    leases = board.active_leases("demo")
    assert [(r["path_prefix"], r["owner_thread"]) for r in leases] == [("src/new", "worker"), ("src/other", "peer")]
    with pytest.raises(ConflictError, match="path lease conflict"):
        board.update_task("demo", "task", owned_paths=["src/other/file"])
    assert board.get("demo", "task").owned_paths == ("src/new",)
    assert board.active_leases("demo") == leases


@pytest.mark.parametrize("project_id", [None, "demo"])
def test_expired_reserved_claim_releases_paths_and_keeps_fenced_decision(board, project_id):
    original = claim(board)
    card = escalate(board, preserve_claim=True, now=101)
    assert board.expire_task_leases(now=109) == []
    board.update_task_context("demo", "task", {"delivery_fence": {"operation_id": "land", "expires_at": 120}})
    assert board.expire_task_leases(now=110) == []
    assert board.get("demo", "task").claim_token == original.claim_token
    assert board.expire_task_leases(project_id="other", now=120) == []
    assert board.expire_task_leases(project_id=project_id, now=120) == [
        {"project_id": "demo", "task_id": "task", "previous_owner": "worker", "state": "escalated"}
    ]
    expired = board.get("demo", "task")
    assert expired.state == "escalated" and expired.escalation_reason == card.escalation_reason
    assert expired.owner_thread is expired.claim_token is expired.claim_lease_until is None
    assert {"claimed_at", "claim_spec_rev", "delivery_fence"}.isdisjoint(expired.context)
    assert expired.context["pre_escalation_snapshot"]["preserve_claim"] is False
    assert expired.context["decision_id"] == card.context["decision_id"]
    assert board.active_leases("demo") == []
    assert board.expire_task_leases(now=121) == []
    settled = board.submit_decision("demo", "task", action="keep_current_plan", expected_decision_id=card.context["decision_id"])
    assert settled.state == "ready" and settled.claim_token is None


@pytest.mark.parametrize("retry", [False, True])
def test_replacement_decision_clears_all_stale_kind_metadata(board, retry):
    claim(board)
    first = escalate(board, signoff_pending={}, questions=[{"question": "Accept?"}], preserve_claim=True)
    board.update_task_context("demo", "task", {"rework_arbitration_meta": {}})
    if retry:
        new = board.record_failure("demo", "task", reason="failed")
        expected = "retry_exhausted"
    else:
        new = escalate(board)
        expected = "human_decision"
    assert get_escalation_kind(new.context) == new.context["escalation_kind"] == expected
    assert {"human_signoff_pending", "rework_arbitration_meta", "decision_questions"}.isdisjoint(new.context)
    assert new.context["escalation_meta"]["source_kind"] == ("system" if retry else "api")
    assert new.context["decision_id"] != first.context["decision_id"]
    assert new.context["pre_escalation_snapshot"]["preserve_claim"] is False


def test_non_review_guidance_is_recorded_without_rework_priority(board):
    escalate(board)
    settled = board.submit_decision("demo", "task", action="apply_guidance_and_requeue", custom_note="Continue")
    assert settled.context["rework_priority"] is False
    assert settled.context["human_decisions"][-1]["action"] == "apply_guidance_and_requeue"


def test_decision_atomically_promotes_checklist_and_updates_context(board):
    claim(board)
    questions = [{"question": "Lock findings?", "options": [{"id": "lock", "label": "Lock", "action": "lock_rework_checklist"}]}]
    escalate(board, questions=questions, escalation_kind="rework_arbitration", preserve_claim=True)
    original = board.update_task_context("demo", "task", {"rework_arbitration_meta": {}, "obsolete": 1})
    leases = board.active_leases("demo")
    kwargs = dict(answers=[{"option_id": "lock"}], expected_decision_id=original.context["decision_id"])
    with pytest.raises(ValidationError, match="canonical JSON"):
        board.submit_decision("demo", "task", **kwargs, extra_context_updates={"invalid": object()})
    assert board.get("demo", "task") == original and board.active_leases("demo") == leases
    updates = {"locked_rework_findings": ["fix"], "obsolete": None}
    settled = board.submit_decision("demo", "task", **kwargs, extra_context_updates=updates)
    assert settled.state == "ready" and settled.context["human_decisions"][-1]["action"] == "lock_rework_checklist"
    assert {"obsolete", "rework_arbitration_meta"}.isdisjoint(settled.context)
    assert settled.context["locked_rework_findings"] == ["fix"]
    assert OPTION_PROMOTABLE_DECISION_ACTIONS.isdisjoint(OPERATOR_PRIVILEGED_DECISION_ACTIONS)
    assert "lock_rework_checklist" not in SAFE_ESCALATION_OPTION_ACTIONS
    with pytest.raises(ConflictError, match="stale"):
        board.submit_decision("demo", "task", **kwargs, extra_context_updates={"locked_rework_findings": None})
    assert board.get("demo", "task") == settled


@pytest.mark.parametrize("escalation", [
    {"signoff_pending": {}}, {"escalation_kind": "rework_arbitration"},
])
def test_raw_requeue_requires_explicit_bypass_for_structured_decisions(board, escalation):
    card = escalate(board, **escalation)
    with pytest.raises(ConflictError, match="/decision"):
        board.requeue_task("demo", "task")
    assert board.get("demo", "task") == card
    settled = board.requeue_task("demo", "task", allow_bypass_arbitration=True)
    assert settled.state == "ready"
    assert {"human_signoff_pending", "decision_id"}.isdisjoint(settled.context)


@pytest.mark.parametrize("state", ["ready", "claimed", "verifying", "done", "cancelled", "escalated"])
@pytest.mark.parametrize("force", [False, True])
def test_requeue_preserves_locked_findings_for_ongoing_work(board, state, force):
    if state in ("claimed", "verifying"):
        claim(board)
    if state == "verifying":
        with board.db.write() as conn:
            conn.execute("UPDATE tasks SET state='verifying' WHERE task_id='task'")
    elif state == "done":
        board.complete_task("demo", "task")
    elif state == "cancelled":
        board.cancel_task("demo", "task", reason="cancel")
    elif state == "escalated":
        escalate(board)
    board.update_task_context("demo", "task", {"locked_rework_findings": ["fix"]})
    settled = board.requeue_task("demo", "task", force_code_rework=force)
    if not force and state in ("claimed", "verifying", "ready"):
        assert settled.context["locked_rework_findings"] == ["fix"]
    else:
        assert "locked_rework_findings" not in settled.context


def test_signoff_blocks_waiver_and_completion_clears_signoff(board):
    card = escalate(board, signoff_pending={})
    with pytest.raises(ConflictError, match="signoff"):
        board.submit_decision("demo", "task", action="waive_pre_land", custom_note="Reviewed", commit_sha="a" * 40)
    assert board.get("demo", "task") == card
    done, _ = board.complete_task("demo", "task", expected_decision_id=card.context["decision_id"])
    assert done.state == "done" and "human_signoff_pending" not in done.context


@pytest.mark.parametrize("target", ["ready", "pending"])
def test_waiver_resets_failure_count_and_settles_dependencies(board, target):
    if target == "pending":
        board.add_task("demo", TaskSpec("parent", "Parent"))
        board.update_task("demo", "task", depends_on=["parent"])
    failed = board.record_failure("demo", "task", reason="retry exhausted")
    assert failed.failure_count == 1 and failed.state == "escalated"
    task = board.submit_decision("demo", "task", action="waive_pre_land", custom_note="Reviewed", commit_sha="a" * 40,
                                 expected_decision_id=failed.context["decision_id"])
    assert (task.state, task.failure_count) == (target, 0)
    assert {"decision_id", "escalation_kind", "escalation_meta"}.isdisjoint(task.context)
    assert task.context["pre_land_waiver"]["decision_id"] == failed.context["decision_id"]


def test_policy_label_edits_require_spec_ack_but_non_policy_and_highlights_do_not(board):
    original = claim(board)
    updated, _, _ = board.update_task("demo", "task", add_labels=["acceptance:manual", "DAG:HIGHLIGHT"])
    rev = original.context["spec_rev"] + 1
    assert updated.context["spec_rev"] == rev and updated.context["claim_spec_rev"] == rev - 1
    assert updated.context["last_spec_change"]["fields"] == ["labels"]
    ack = board.ack_task_spec("demo", "task", claim_token=original.claim_token, expected_rev=rev)
    assert ack.context["claim_spec_rev"] == rev
    # Pure visual highlight, benign non-policy labels, and case-only changes do not bump spec_rev
    benign, _, _ = board.update_task("demo", "task", labels=["dag:highlight:urgent", "chore", "ACCEPTANCE:MANUAL"])
    assert benign.context["spec_rev"] == rev
    # Removing a policy label bumps spec_rev
    removed, _, _ = board.update_task("demo", "task", remove_labels=["ACCEPTANCE:MANUAL"])
    assert removed.context["spec_rev"] == rev + 1
    # Project-configured pre_land_review / acceptance_rules labels also bump spec_rev and obey delivery_fence
    board.update_task_context("demo", "task", {"delivery_fence": {"operation_id": "land", "expires_at": 150}})
    with pytest.raises(ConflictError, match="delivery_fence"):
        board.update_task("demo", "task", add_labels=["acceptance:manual"], now=120)
    highlight, _, _ = board.update_task("demo", "task", remove_labels=["dag:highlight:urgent"], now=120)
    assert highlight.context["spec_rev"] == rev + 1
