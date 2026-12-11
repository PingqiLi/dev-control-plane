"""The distiller may consume only the evidence returned by its dossier request."""
import ast
import graphlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from dcp.core.errors import ConflictError, ValidationError
from dcp.core.tasks import TaskBoard, TaskSpec
from dcp.pipeline import compound as c
from test_compound_core_and_cadence import NOW, add, db, event, report, spec
from test_patrol import _insert_op, _insert_vrun


def test_compound_import_graph_including_function_local_imports():
    package = Path(c.__file__).parent
    graph = {}
    for path in package.glob("*.py"):
        imports = set()
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if (node.level == 1 and not module) or module == c.__name__:
                    imports.update(a.name for a in node.names)
                elif node.level == 1:
                    imports.add(module)
                elif module.startswith(c.__name__ + "."):
                    imports.add(module.split(".")[-1])
            elif isinstance(node, ast.Import):
                imports.update(a.name.split(".")[-1] for a in node.names if a.name.startswith(c.__name__ + "."))
        graph[path.stem] = imports
    tuple(graphlib.TopologicalSorter(graph).static_order())


@pytest.mark.parametrize("change_in_flight", [False, True])
def test_slow_batch_retains_overflow_and_concurrent_evidence(db, change_in_flight):
    project = spec(enabled=True, collect=True, distill=True, auto_create_governance_tasks=True)
    for i in range(9):
        add(db, f"case-{i}", ctx={"review_reject_count": 1})
    c.collect_compound_signals(db, project, now=NOW)
    pending = c.load_compound_state(db, "demo")[1]["pending_evidence"]
    dossier = c.build_compound_distill_dossier(db, project, mode="slow", now=NOW)
    shown = [case["root_task_id"] for case in dossier["cases"]]
    assert len(shown) == 8 and set(dossier["batch_families"]) == set(shown)
    overflow, = set(pending) - set(shown)
    expected = {overflow: pending[overflow]}
    if change_in_flight:
        add(db, "new", ctx={"review_reject_count": 1})
        # Even another occurrence of the same signal at the same timestamp is a new version.
        event(db, shown[0], "review_rejected", now=NOW)
        c.collect_compound_signals(db, project, now=NOW)
        updated = c.load_compound_state(db, "demo")[1]["pending_evidence"]
        expected.update({k: updated[k] for k in (shown[0], "new")})

    raw = report("slow", refs=[shown[-1]])
    def submit(_):
        return c.record_compound_distill_run(db, project, raw, dossier_sha256=dossier["dossier_sha256"], now=NOW + 1)

    with ThreadPoolExecutor(2) as pool:
        receipts = list(pool.map(submit, range(2)))
    final_receipt = submit(None)
    assert all(r["run_id"] == final_receipt["run_id"] for r in receipts)
    assert submit(None) == final_receipt and final_receipt["auto_created_task"]["task_id"]
    assert c.load_compound_state(db, "demo")[1]["pending_evidence"] == expected
    with pytest.raises(ConflictError, match="different report"):
        c.record_compound_distill_run(db, project, report("slow", refs=["fiction"]), dossier_sha256=dossier["dossier_sha256"])
    assert len(db.list_audit("demo", action="distill_recorded")) == 1
    assert len([t for t in TaskBoard(db).list_tasks("demo") if t.context.get("compound_governance")]) == 1
    with db.write() as conn:
        conn.execute("DELETE FROM audit_log WHERE entity_type='compound'")
    assert submit(None) == final_receipt
    assert not db.list_audit("demo", action="distill_recorded")


@pytest.mark.parametrize("refs", [[], ["invented"], ["case-0", "case-8"]])
def test_rejects_unshown_evidence_before_any_governance_side_effect(db, refs):
    project = spec(enabled=True, collect=True, distill=True, auto_create_governance_tasks=True)
    for i in range(9):
        add(db, f"case-{i}", ctx={"review_reject_count": 1})
    c.collect_compound_signals(db, project, now=NOW)
    dossier = c.build_compound_distill_dossier(db, project, mode="slow", now=NOW)
    before = c.load_compound_state(db, "demo")
    with pytest.raises(ValidationError, match="evidence_tasks"):
        c.record_compound_distill_run(db, project, report("slow", refs=refs), dossier_sha256=dossier["dossier_sha256"])
    assert c.load_compound_state(db, "demo") == before
    assert not db.list_audit("demo", entity_type="compound")
    assert len(TaskBoard(db).list_tasks("demo")) == 9


def test_large_split_family_preserves_members_outside_case(db):
    project = spec(enabled=True, collect=True, distill=True)
    for i in range(34):
        add(db, f"split-{i:02}", ctx={"parent_task_id": "root", "review_reject_count": 1})
    c.collect_compound_signals(db, project, now=NOW)
    dossier = c.build_compound_distill_dossier(db, project, mode="slow", now=NOW)
    assert len(dossier["cases"][0]["task_ids"]) == 32
    c.record_compound_distill_run(db, project, report("slow"), dossier_sha256=dossier["dossier_sha256"], now=NOW)
    pending = c.load_compound_state(db, "demo")[1]["pending_evidence"]["root"]
    assert pending["task_ids"] == ["split-32", "split-33"]


def test_patrol_patterns_are_citable_and_do_not_reappear_after_consumption(db):
    project = spec(enabled=True, collect=True, distill=True)
    for i in range(2):
        tid = f"source-{i}"
        TaskBoard(db).add_task("demo", TaskSpec(tid, tid), now=NOW)
        _insert_op(db, project_id="demo", operation_id=str(i), aggregate_key=f"task:{tid}", kind="deliver",
                   payload=dict(commit_sha=str(i), changed_files_verified=True, changed_files=["pkg/a.py", "pkg/b.py"]),
                   state="succeeded", created_at=i, updated_at=i)
        _insert_vrun(db, project_id="demo", run_id=tid, aggregate_key=f"task:{tid}", commit_sha=str(i),
                     status="failed", summary={"wiring_check_failed": True}, created_at=i, updated_at=i)
    c.collect_compound_signals(db, project, now=NOW)
    assert not c.build_compound_distill_dossier(db, project, mode="fast", now=NOW)["cases"]
    dossier = c.build_compound_distill_dossier(db, project, mode="slow", now=NOW)
    cases = dossier["cases"]
    assert {case["signals"][0] for case in cases} == {"high_churn_files", "coupled_files", "recurring_wiring_failures"}
    assert all(case["task_ids"] == ["source-0", "source-1"] for case in cases)
    assert len(dossier["batch_families"]) == 4
    c.record_compound_distill_run(db, project, report("slow", refs=["source-1"]),
                                  dossier_sha256=dossier["dossier_sha256"], now=NOW)
    c.collect_compound_signals(db, project, now=NOW + 1)
    assert not c.load_compound_state(db, "demo")[1]["pending_evidence"]

def test_collect_limits_terminal_reads_and_resolves_older_evidence_sources(db, monkeypatch):
    from dcp.core.tasks import TaskRecord

    project = spec(enabled=True, collect=True)
    for i in range(18):
        add(db, f"old-{i}", now=1)
    with db.write() as conn:
        conn.execute("UPDATE tasks SET state='done'")
    add(db, "active", ctx={"parent_task_id": "old-1", "review_reject_count": 1})
    event(db, "old-0", "review_rejected")
    reads = []
    original = TaskRecord.from_row
    def counted(row):
        reads.append(row["task_id"])
        return original(row)
    monkeypatch.setattr(TaskRecord, "from_row", staticmethod(counted))
    c.collect_compound_signals(db, project, now=NOW)
    assert set(reads) == {"active", "old-0", "old-1"}
    assert set(c.load_compound_state(db, "demo")[1]["pending_evidence"]) == {"old-0", "old-1"}


def test_slow_submit_rejects_missing_unknown_or_conflicting_digests(db):
    project = spec(enabled=True, collect=True, distill=True)
    add(db, "case", ctx={"review_reject_count": 1})
    c.collect_compound_signals(db, project, now=NOW)
    digest = c.build_compound_distill_dossier(db, project, mode="slow", now=NOW)["dossier_sha256"]
    before = c.load_compound_state(db, "demo")
    for provided, echoed in [(None, None), ("a" * 64, None), (digest, "b" * 64)]:
        with pytest.raises(ValidationError, match="dossier"):
            c.record_compound_distill_run(db, project, report("slow") | {"dossier_sha256": echoed}, dossier_sha256=provided)
    assert c.load_compound_state(db, "demo") == before


def deliver(db, tid, sha, when, paths=("pkg/a.py", "pkg/b.py")):
    _insert_op(db, project_id="demo", operation_id=sha, aggregate_key=f"task:{tid}", kind="deliver",
               payload=dict(commit_sha=sha, changed_files_verified=True, changed_files=list(paths)),
               state="succeeded", created_at=when, updated_at=when)


def test_window_rolloff_only_requeues_patterns_with_new_sources(db):
    project = spec(enabled=True, collect=True, distill=True)
    for i in range(3):
        tid = f"source-{i}"
        add(db, tid)
        deliver(db, tid, tid, i)
        _insert_vrun(db, project_id="demo", run_id=tid, aggregate_key=f"task:{tid}", commit_sha=tid,
                     status="failed", summary={"wiring_check_failed": True}, created_at=i, updated_at=i)
    c.collect_compound_signals(db, project, now=NOW)
    dossier = c.build_compound_distill_dossier(db, project, mode="slow", now=NOW)
    assert len(dossier["cases"]) == 4
    c.record_compound_distill_run(db, project, report("slow"), dossier_sha256=dossier["dossier_sha256"], now=NOW)
    for i in range(200):
        tid = f"unrelated-{i}"
        deliver(db, tid, tid, i + 3, [tid])
        _insert_vrun(db, project_id="demo", run_id=tid, aggregate_key=f"task:{tid}", commit_sha=tid,
                     status="passed", summary={}, created_at=i + 3, updated_at=i + 3)
        # At 198 unrelated records the original three shrink to two. At 200 they disappear.
        if i + 1 in (198, 200):
            c.collect_compound_signals(db, project, now=NOW + i)
            assert not c.load_compound_state(db, "demo")[1]["pending_evidence"]

    # Fresh commits and runs on the same pair of tasks only renew the churn and wiring evidence.
    for i in (1, 2):
        tid = f"source-{i}"
        deliver(db, tid, f"new-head-{i}", 300 + i)
        _insert_vrun(db, project_id="demo", run_id=f"new-run-{i}", aggregate_key=f"task:{tid}", commit_sha=f"new-head-{i}",
                     status="failed", summary={"wiring_check_failed": True}, created_at=300 + i, updated_at=300 + i)
    c.collect_compound_signals(db, project, now=NOW + 301)
    pending = c.load_compound_state(db, "demo")[1]["pending_evidence"]
    assert sorted(f["signals"][0] for f in pending.values()) == [
        "high_churn_files", "high_churn_files", "recurring_wiring_failures"]
    add(db, "new-task")
    deliver(db, "new-task", "another-head", 503)
    c.collect_compound_signals(db, project, now=NOW + 503)
    assert len(c.load_compound_state(db, "demo")[1]["pending_evidence"]) == 4


def test_uncitable_patterns_never_take_a_case_slot(db):
    project = spec(enabled=True, collect=True)
    add(db, "governance", ctx={"compound_governance": True})
    for i, tid in enumerate(["governance", "deleted"]):
        deliver(db, tid, tid, i)
    c.collect_compound_signals(db, project, now=NOW)
    assert not c.load_compound_state(db, "demo")[1]["pending_evidence"]
    assert not c.build_compound_distill_dossier(db, project, mode="slow", now=NOW)["cases"]


@pytest.mark.parametrize("new_delivery", [False, True])
def test_displayed_pattern_consumption_after_source_changes(db, new_delivery):
    project = spec(enabled=True, collect=True, distill=True)
    for i, tid in enumerate(["kept", "removed", "governance"]):
        add(db, tid)
        deliver(db, tid, tid, i, ["x"])
    c.collect_compound_signals(db, project, now=NOW)
    TaskBoard(db).update_task_context("demo", "governance", {"compound_governance": True})
    with db.write() as conn:
        conn.execute("DELETE FROM tasks WHERE task_id='removed'")
    dossier = c.build_compound_distill_dossier(db, project, mode="slow", now=NOW)
    case, = dossier["cases"]
    assert case["task_ids"] == ["kept"]
    if new_delivery:
        deliver(db, "kept", "new", 4, ["x"])
        c.collect_compound_signals(db, project, now=NOW + 1)
    c.record_compound_distill_run(db, project, report("slow", refs=["kept"]),
                                  dossier_sha256=dossier["dossier_sha256"], now=NOW + 2)
    state = c.load_compound_state(db, "demo")[1]
    root = case["root_task_id"]
    assert (root in state["pending_evidence"]) == new_delivery
    assert (root in state["distilled_family_ids"]) != new_delivery


def test_refreshing_a_frozen_batch_keeps_it_through_lru_eviction(db):
    from dcp.pipeline.compound.state import freeze_batch

    for i in range(64):
        freeze_batch(db, "demo", str(i), {"cases": {}})
    freeze_batch(db, "demo", "0", {"cases": {"replacement": []}})
    freeze_batch(db, "demo", "64", {"cases": {}})
    batches = db.kv_get("demo", "compound", "batches")[1]
    assert [b["digest"] for b in batches] == [str(i) for i in range(2, 64)] + ["0", "64"]
    assert batches[-2]["cases"] == {}


def test_batch_cleanup_and_receipt_roll_back_together(db, monkeypatch):
    project = spec(enabled=True, collect=True, distill=True)
    add(db, "case", ctx={"review_reject_count": 1})
    c.collect_compound_signals(db, project, now=NOW)
    digest = c.build_compound_distill_dossier(db, project, mode="slow", now=NOW)["dossier_sha256"]
    before = c.load_compound_state(db, "demo")
    write = db.kv_cas_put_in_tx

    def fail_cleanup(conn, pid, namespace, key, value, **kwargs):
        if namespace == "compound" and key == "batches":
            raise RuntimeError("cleanup failed")
        return write(conn, pid, namespace, key, value, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(db, "kv_cas_put_in_tx", fail_cleanup)
        with pytest.raises(RuntimeError, match="cleanup failed"):
            c.record_compound_distill_run(db, project, report("slow"), dossier_sha256=digest)
    assert c.load_compound_state(db, "demo") == before
    assert db.kv_get("demo", "compound.run_receipts", digest) is None
    assert not db.list_audit("demo", action="distill_recorded")
    assert c.record_compound_distill_run(db, project, report("slow"), dossier_sha256=digest)["run_id"] == digest


def test_bounded_context_fingerprints_preserve_dedup_after_eviction(db, monkeypatch):
    from dcp.pipeline.compound import state

    monkeypatch.setattr(state, "_HOT_CONTEXT_LIMIT", 2)
    project = spec(enabled=True, collect=True, distill=True)
    for i in range(4):
        add(db, str(i), ctx={"review_reject_count": 1}, now=NOW + i)
    c.collect_compound_signals(db, project, now=NOW + 5)
    dossier = c.build_compound_distill_dossier(db, project, mode="slow", now=NOW + 5)
    c.record_compound_distill_run(db, project, report("slow"), dossier_sha256=dossier["dossier_sha256"], now=NOW + 5)
    c.collect_compound_signals(db, project, now=NOW + 6)
    current = c.load_compound_state(db, "demo")[1]
    assert set(current["context_signal_fingerprints"]) == {"2", "3"}
    assert not current["pending_evidence"]
    TaskBoard(db).update_task_context("demo", "0", {"review_reject_count": 2})
    c.collect_compound_signals(db, project, now=NOW + 7)
    current = c.load_compound_state(db, "demo")[1]
    assert set(current["context_signal_fingerprints"]) == {"0", "3"}
    assert set(current["pending_evidence"]) == {"0"}


def test_history_retention_keeps_recent_families_and_current_sources(db, monkeypatch):
    from dcp.pipeline.compound import cadence

    monkeypatch.setattr(cadence, "_HISTORY_FAMILY_LIMIT", 2)
    monkeypatch.setattr(cadence, "_HISTORY_SOURCE_LIMIT", 3)
    state = {"pending_evidence": {}}
    def collect(path, sources, at):
        row = {"path": path, "task_ids": ["citable"], "commit_ids": sources, "commit_count": len(sources)}
        return cadence._historical_families({"high_churn_files": [row]}, state, {"citable": True}, at)

    first, = collect("a", ["1", "2"], 1)
    second, = collect("b", ["1", "2"], 2)
    assert not collect("a", ["1", "2"], 3)
    third, = collect("c", ["1", "2"], 4)
    assert set(state["historical_versions"]) == {first, third}
    assert second not in state["historical_versions"]
    collect("a", ["2", "3"], 5)
    collect("a", ["2", "4"], 6)
    assert state["historical_versions"][first]["sources"] == ["3", "2", "4"]


def test_legacy_consumed_window_establishes_source_baseline_after_rolloff():
    from dcp.core.schema import sha256_json
    from dcp.pipeline.compound.cadence import _historical_families

    key = f"history/high_churn_files/{sha256_json('a.py')}"
    old = {"path": "a.py", "task_ids": ["task"], "commit_count": 3, "source_version": sha256_json(["1", "2", "3"])}
    state = {"pending_evidence": {}, "historical_versions": {key: sha256_json([old, ["task"]])}}
    row = {**old, "commit_count": 2, "commit_ids": ["2", "3"], "source_version": sha256_json(["2", "3"])}
    patterns = {"high_churn_files": [row]}
    assert not _historical_families(patterns, state, {"task": True}, NOW)
    row.update(commit_ids=["3", "4"], source_version=sha256_json(["3", "4"]))
    assert set(_historical_families(patterns, state, {"task": True}, NOW + 1)) == {key}


def test_injection_backfills_missing_exposure_with_identical_card_ids(db):
    old = {"card_ids": ["a"], "holdout": False, "exposures": {}, "mounts": [], "recorded_at": NOW}
    db.kv_cas_put("demo", "compound", "telemetry", {"receipts": {"task": old}})
    assert c.record_compound_injection_receipt(db, "demo", "task", card_ids=["a"], now=NOW + 1)
    saved = c.load_task_receipts(db, "demo", ["task"])["task"]
    assert saved["exposures"]["a"]["first_injected_at"] == NOW + 1
    assert not c.record_compound_injection_receipt(db, "demo", "task", card_ids=["a"], now=NOW + 2)
