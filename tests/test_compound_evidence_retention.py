"""The model budget must not control retention of already observed failures."""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from dcp.cli.compound import _distill
from dcp.core.tasks import TaskBoard, TaskSpec
from dcp.pipeline import compound as c
from test_compound_v2_flywheel import (
    NOW, db, governance_db, governance_tasks, project, proposal, report, state, submit_report,
)


def reject(db, tid, root=None, key="risk-input", at=NOW):
    finding = {"trigger": "empty input", "location": "src/module.py:3", "detail": "private free text"}
    if key:
        finding["check_ref"] = key
    ctx = {"review_feedback": {"verdict": "reject", "at": at, "commit_sha": "a"*40, "findings": [finding]}}
    if root:
        ctx["root_task_id"] = root
    TaskBoard(db).add_task("demo", TaskSpec(tid, "Same title", owned_paths=("src/module.py",), context=ctx), now=at)


def test_full_quota_collects_recurrence_without_promoting_siblings(db):
    spec = project(auto_create_governance_tasks=True, max_open_governance_tasks=1,
                   min_evidence_tasks_for_proposal=2, fast_coalesce_seconds=0, pause_distill_on_backlog=True)
    board = TaskBoard(db)
    board.add_task("demo", TaskSpec("gov", "Busy", labels=("compound:governance",)), now=NOW-1)
    reject(db, "first")
    reject(db, "child", "first")
    c.collect_compound_signals(db, spec, now=NOW)
    candidate = proposal("solution_card") | {"evidence_tasks": ["first", "child"]}
    receipt = submit_report(db, spec, report(candidate), now=NOW)
    assert receipt["proposals_count"] == 0 and receipt["suppressed_proposals_count"] == 1
    assert "first" in state(db)["pending_evidence"]
    reject(db, "other", at=NOW+1)
    reject(db, "unknown", key=None, at=NOW+1)
    reject(db, "different", key="risk-retry", at=NOW+1)
    collected = c.collect_compound_signals(db, spec, now=NOW+1)
    assert collected["triggers"]["paused_for_backlog"] and not collected["triggers"]["due"]
    assert not collected["auto_drained_task"] and not state(db)["pending_proposals"]
    for mode in ("fast", "slow"):
        data = c.build_compound_distill_dossier(db, spec, mode=mode, dry_run=True, now=NOW+1)
        assert not data["triggers"][mode]["due"]
        grouped, = data["recurrences"]
        assert grouped["mechanism_id"] == "risk-input" and grouped["roots"] == ["first", "other"]
        assert data["failure_examples"]["unknown"][0]["mechanism_id"] is None
        assert "private free text" not in str(data)
        assert data["failure_examples"]["first"][0]["trigger"] == "empty input"
    board.complete_task("demo", "gov", now=NOW+2)
    actual = candidate | {"evidence_tasks": ["first", "other"]}
    result = submit_report(db, spec, report(actual), now=NOW+3)
    assert result["proposals_count"] == 1 and result["auto_created_task"]["kind"] == "curate"


def test_missing_and_repaired_evidence_preserved_across_collection(db):
    spec = project(min_evidence_tasks_for_proposal=2)
    reject(db, "one")
    c.collect_compound_signals(db, spec, now=NOW)
    withheld = proposal("process_fix") | {"evidence_tasks": ["one"]}
    submit_report(db, spec, report(withheld), now=NOW)
    assert "one" in state(db)["pending_evidence"]
    board = TaskBoard(db)
    board.update_task_context("demo", "one", {"review_feedback": None}, now=NOW+1)
    board.complete_task("demo", "one", summary={"commit_sha": "b"*40}, now=NOW+2)
    c.collect_compound_signals(db, spec, now=NOW+3)
    dossier = c.build_compound_distill_dossier(db, spec, mode="fast", now=NOW+3)
    example, = dossier["failure_examples"]["one"]
    assert example["mechanism_id"] == "risk-input" and example["fix_commit"] == "b"*40
    assert not example["guard_test"] and not dossier["recurrences"]


def test_pending_overflow_refills_and_never_replays_closed_items(governance_db):
    db = governance_db
    spec = project()
    work = [proposal("rubric_update", f"Rule {i}") for i in range(24)]
    for offset in range(0, 24, 8):
        submit_report(db, spec, report(*work[offset:offset+8]), now=NOW+offset)
    ids = [c.compute_proposal_id(p) for p in work]
    status = c.build_compound_status_view(db, spec, now=NOW+30)
    assert status["pending_overflow_count"] == 4
    assert [p["proposal_id"] for p in status["pending_proposals"]] == ids[:20]
    submit_report(db, spec, report(*work[-4:]), now=NOW+30)
    assert state(db)["pending_overflow_count"] == 4
    for i in range(4):
        c.dismiss_compound_proposal(db, spec, ids[i], now=NOW+32+i)
    before = state(db)["pending_proposals"]
    assert [p["proposal_id"] for p in before] == ids[4:]
    assert state(db)["pending_overflow_count"] == 0
    submit_report(db, spec, report(*work[:4]), now=NOW+40)
    assert state(db)["pending_proposals"] == before


def test_oldest_eligible_candidate_wins_and_single_drain_on_race(governance_db):
    db = governance_db
    code = proposal("rubric_update", "Oldest")
    submit_report(db, project(), report(code), now=NOW)
    submit_report(db, project(), report(proposal("solution_card")), now=NOW+1)
    cfg = project(auto_create_governance_tasks=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: c.drain_pending_compound_governance(db, cfg, now=NOW+3), range(2)))
    created, = [v for v in results if v]
    assert len(governance_tasks(db)) == 1 and created["proposal_id"] == c.compute_proposal_id(code)
    assert c.drain_pending_compound_governance(db, project(enabled=False), now=NOW+6) is None


def test_backpressure_does_not_spend_model_budget():
    class Client:
        def request(self, method, path, *args):
            assert path.endswith("/status")
            return {"effective": {"distill": True}, "triggers": {"paused_for_backlog": True}}
    args = SimpleNamespace(force=True, mode="fast", dry_run=False)
    assert _distill(args, Client(), "/demo", None)["reason"] == "backlog_paused"

def test_new_recurrence_survives_no_action_and_a_small_batch(db):
    cfg = project(min_evidence_tasks_for_proposal=2, max_cases_per_batch=2)
    reject(db, "first")
    c.collect_compound_signals(db, cfg, now=NOW)
    submit_report(db, cfg, report(), now=NOW)
    reject(db, "second", at=NOW+1)
    reject(db, "unrelated", key="different", at=NOW+2)
    c.collect_compound_signals(db, cfg, now=NOW+3)
    data = c.build_compound_distill_dossier(db, cfg, mode="slow", now=NOW+3)
    assert data["recurrences"] == [{"mechanism_id": "risk-input", "roots": ["first", "second"]}]
    p = proposal("solution_card") | {"evidence_tasks": ["first", "second"]}
    submit_report(db, cfg, report(p), now=NOW+3)
    reject(db, "third", at=NOW+4)
    reject(db, "fourth", at=NOW+5)
    c.collect_compound_signals(db, cfg, now=NOW+6)
    submit_report(db, cfg, report(p | {"title": "Alternative title", "evidence_tasks": ["third", "fourth"]}), now=NOW+6)
    merged, = state(db)["pending_proposals"]
    assert set(merged["evidence_tasks"]) == {"first", "second", "third", "fourth"}
