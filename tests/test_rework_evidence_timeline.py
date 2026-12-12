"""Replay first submissions and exposures using actual task, operation and receipt stores."""
import pytest

from dcp.core import StateDB, TaskBoard, TaskSpec
from dcp.core.projects import ProjectRegistry, ProjectSpec
from dcp.pipeline import compound
from test_patrol import _insert_op

NOW = 1_780_000_000.0


@pytest.fixture
def db(tmp_path):
    db = StateDB(tmp_path / "metrics.db")
    for pid in ("demo", "other"):
        ProjectRegistry(db).register(spec(pid))
    yield db
    db.close()


def spec(pid="demo"):
    return ProjectSpec.from_dict({"project": {"id": pid}, "compound": {"enabled": True, "collect": True}})


def task(db, tid="T", pid="demo", **ctx):
    return TaskBoard(db).add_task(pid, TaskSpec(tid, tid, context=ctx), now=NOW)


def deliver(db, *, pid="demo", tid="T", at=10, verdict="pass", sha="a", fp="fp1", kind="deliver", error=None):
    review = {"verdict": verdict, "fingerprint": fp, "commit_sha": sha, "recorded_at": NOW + at + 1}
    _insert_op(db, project_id=pid, operation_id=f"{tid}-{at}", aggregate_key="pr:1", kind=kind,
               payload={"task_id": tid, "commit_sha": sha, "claim_token": "private"},
               state="failed" if error or verdict == "reject" else "succeeded",
               result={"pre_land_review": review}, error=error, created_at=NOW + at, updated_at=NOW + at + 1)


def expose(db, when, ids=("card",), hold=False, version="v1"):
    return compound.record_compound_injection_receipt(
        db, "demo", "T", card_ids=ids, card_versions={cid: version for cid in ids}, holdout=hold, now=NOW + when)


def facts(db, **kw):
    from dcp.pipeline.rework_evidence import read_rework_facts

    tasks = {t.task_id: t for t in TaskBoard(db).list_tasks("demo")}
    return read_rework_facts(db, "demo", tasks, compound.load_task_receipts(db, "demo", tasks), now=NOW + 100, **kw)


def test_late_repair_cannot_fail_first_pass_for_injected_group(db):
    task(db, first_reject_at=NOW + 11, review_reject_count=1)
    deliver(db, verdict="reject")
    expose(db, 12)
    deliver(db, at=13, sha="b", fp="fp2")
    TaskBoard(db).complete_task("demo", "T", now=NOW + 15)
    roi = compound.collect_compound_signals(db, spec(), now=NOW + 20)["roi_summary"]
    assert roi["injected_done_30d"] == 0
    assert roi["timing"]["late"] == 1
    item = facts(db)["T"]
    assert item.first_submit == NOW + 10 and item.completed == NOW + 15
    assert item.cohort == "late" and item.first_exposure == NOW + 12


@pytest.mark.parametrize(("ids", "hold", "at", "cohort"), [
    (["card"], False, 1, "injected"), ([], True, 1, "holdout"), ([], False, 1, "unmatched"),
    (["card"], False, 10, "unknown"), (["card"], False, 11, "late"),
])
def test_temporal_assignment_survives_reclaim_and_scope_change(db, ids, hold, at, cohort):
    task(db)
    expose(db, at, ids, hold)
    deliver(db)
    TaskBoard(db).complete_task("demo", "T", now=NOW + 20)
    original = facts(db)["T"]
    assert original.cohort == cohort
    expose(db, 23, ("card", "new"), version="v2")
    expose(db, 24, (), True)
    TaskBoard(db).update_task_context("demo", "T", {"owner_gen": 8, "spec_rev": 12}, now=NOW + 25)
    later = facts(db)["T"]
    assert later.cohort == cohort and later.completed == NOW + 20
    if ids:
        assert later.versions == {"card": "v1"}
    if cohort == "unknown":
        assert later.first_pass is None


def test_replay_isolation_and_non_defect_causes(db):
    task(db, root_task_id="parent", review_feedback={"verdict": "reject", "review_fingerprint": "fp1",
         "at": NOW + 11, "commit_sha": "a"})
    task(db, pid="other")
    deliver(db, pid="other", at=1)
    expose(db, 2)
    deliver(db, at=3, kind="verify")
    deliver(db, verdict="reject")
    deliver(db, at=13, verdict="reject")
    deliver(db, at=15, error="verification_failed:tests", sha="b", fp="fp2")
    deliver(db, at=17, error="pre_land_review_unavailable", verdict="error", sha="c", fp="fp3")
    for action, diff in [("task.requeue", {}), ("task.update", {"acceptance": {"before": [], "after": ["x"]}})]:
        db.append_audit(project_id="demo", entity_type="task", entity_id="T", action=action,
                        actor="dependency_discovered", diff=diff, now=NOW + 21)
    item = facts(db, page_size=1)["T"]
    assert item == facts(db, page_size=3)["T"]
    assert item.root == "parent" and item.first_submit == NOW + 10
    assert item.rejects == (NOW + 11,)
    assert [s.commit for s in item.submissions] == ["a", "b", "c"]
    assert item.causes == {"verification", "infrastructure", "handoff", "contract_change", "review_rejected"}
    assert "private" not in repr(item)
    assert item.completed is None


def test_archived_receipt_and_done_timestamp_survive_restart(db, tmp_path):
    task(db)
    expose(db, 2, (), True)
    deliver(db)
    TaskBoard(db).complete_task("demo", "T", now=NOW + 20)
    expose(db, 25, ("new",))
    for n in range(401):
        compound.record_compound_injection_receipt(db, "demo", str(n), card_ids=["other"], now=NOW + 26)
    assert "T" not in compound.load_compound_telemetry(db, "demo")["receipts"]
    db.close()
    reopened = StateDB(tmp_path / "metrics.db")
    try:
        item = facts(reopened)["T"]
        assert item.cohort == "holdout" and item.completed == NOW + 20
    finally:
        reopened.close()


def test_missing_history_and_bounded_reads_are_not_passes(db):
    task(db)
    expose(db, 1)
    TaskBoard(db).complete_task("demo", "T", now=NOW + 40)
    assert facts(db)["T"].first_pass is None
    for i in range(12):
        deliver(db, at=10 + i, sha=str(i), fp=str(i))
    item = facts(db, page_size=2, max_pages=2)["T"]
    assert item.first_pass is None and item.cohort == "unknown"
    db.kv_cas_put("demo", "compound", "audit_gap_before_seq", 1000)
    assert facts(db)["T"].first_pass is None

def test_no_delivery_and_late_legacy_receipt_remain_unknown(db):
    task(db, first_reject_at=NOW + 3, review_reject_count=1)
    expose(db, 5)
    TaskBoard(db).complete_task("demo", "T", now=NOW + 10)
    roi = compound.collect_compound_signals(db, spec(), now=NOW + 15)["roi_summary"]
    assert roi["timing"]["unknown"] == 1 and roi["injected_done_30d"] == 0


def test_first_holdout_assignment_is_not_rewritten_by_new_exposure(db):
    task(db)
    expose(db, 1, ids=(), hold=True)
    expose(db, 2, ids=("real",))
    deliver(db)
    assert facts(db)["T"].cohort == "holdout"


def test_tied_holdout_and_submission_cannot_be_a_pass(db):
    task(db)
    expose(db, 10, ids=(), hold=True)
    deliver(db)
    TaskBoard(db).complete_task("demo", "T", now=NOW + 12)
    assert facts(db)["T"].first_pass is None


def test_scope_expansion_checks_before_and_after_submission_have_distinct_attribution(db):
    task(db)
    expose(db, 1, ("opening",), version="initial")
    for when, name in ((3, "before"), (10, "tied"), (12, "after")):
        compound.record_compound_injection_receipt(
            db, "demo", "T", card_ids=[name], card_versions={name: name},
            mounts=[{"id": name, "check_ref": "risk-" + name}], now=NOW + when)
    deliver(db)
    fact = facts(db)["T"]
    assert fact.cohort == "injected" and fact.first_exposure == NOW + 1
    assert fact.versions == {"opening": "initial", "before": "before"}
    assert fact.check_refs == {"risk-before"}
    assert set(compound.load_task_receipts(db, "demo", ["T"])["T"]["exposures"]) == {
        "opening", "before", "tied", "after",
    }
