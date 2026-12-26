from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from dcp.core.db import StateDB
from dcp.core.errors import ConflictError, ValidationError
from dcp.core.projects import ProjectRegistry, ProjectSpec
from dcp.core.tasks import (
    MAX_TASK_TEXT_CHARS,
    TaskBoard,
    TaskSpec,
    compute_path_cluster,
    sanitize_public_task_context,
)


@pytest.fixture
def board(tmp_path: Path) -> TaskBoard:
    db = StateDB(tmp_path / "tasks.sqlite3")
    registry = ProjectRegistry(db)
    for pid in ("demo", "other"):
        registry.register(ProjectSpec(pid, "local", "localhost", pid, f"org/{pid}", "main", "generic.v1"))
    return TaskBoard(db)


def add(board, task_id, *, project="demo", now=1, **fields):
    return board.add_task(project, TaskSpec(task_id, f"Handle {task_id}", **fields), now=now)


def bucket(board, task_id="bucket", **fields):
    return add(board, task_id, context={"consolidation_open": True, "consolidation_bucket": "changes"}, **fields)


def append(board, **fields):
    return board.append_to_open_bucket("demo", bucket_key="changes", **fields)


def pins(board, task_id):
    with board.db.read() as conn:
        return set(map(tuple, conn.execute(
            "SELECT owner_type, sha256 FROM cas_pins WHERE owner_id IN (?, ?)",
            (f"demo:{task_id}", f"demo:{task_id}:description"),
        )))


def audit(board, action):
    return [entry["entity_id"] for entry in board.db.list_audit("demo", action=action)]


@pytest.mark.parametrize("key", [
    "consolidated_into", "consolidated_children", "completed_via_consolidation",
    "consolidation_open", "consolidation_bucket", "merged_sources",
])
def test_public_context_cannot_spoof_consolidation(key):
    with pytest.raises(ValidationError, match="reserved"):
        sanitize_public_task_context({key: True})


@pytest.mark.parametrize(("path", "cluster"), [
    ("", "root"), ("file", "file"), ("tests/unit/test_x.py", "tests/unit"),
    ("src/a/file.py", "src/a"), ("packages/a/b/file.py", "packages/a/b"),
    ("domains/a/b/file.py", "domains/a/b"), ("services/a/b/file.py", "services/a/b"),
    ("libs/a/b/file.py", "libs/a/b"), ("src/a/b/c/file.py", "src/a/b"),
])
def test_path_clusters(path, cluster):
    assert compute_path_cluster(path) == cluster


def test_bucket_appends_full_text_replaces_only_its_pins_and_seals(board):
    original = "正文 " * 4000
    old = bucket(board, description=original, owned_paths=("src/a",), acceptance=("first",), labels=("area:x",))
    other = add(board, "same-text", description=original)
    first = append(board, new_paths=iter(("src//a", "src/b")), new_acceptance=(" first ", "second", "second"),
                   append_description="change one", priority=25, add_labels=("area:x", "area:y"),
                   source_meta={"id": 5}, max_paths=3)
    assert first.owned_paths == ("src/a", "src/b")
    assert first.acceptance == ("first", "second")
    assert first.context["labels"] == ["area:x", "area:y"]
    assert first.context["consolidation_open"] is True
    final = append(board, new_paths=("src/c",), append_description="change two", priority=80,
                   source_meta={"id": 7}, max_paths=3)
    assert final.priority == 25
    assert final.context["merged_sources"] == [{"id": 5}, {"id": 7}]
    assert final.context["consolidation_open"] is False
    assert append(board, new_paths=("src/d",)) is None
    assert board.read_task_text("demo", "bucket", "description")["text"] == "\n\n---\n\n".join(
        [original, "change one", "change two"]
    )
    digest = final.context["description_cas_sha256"]
    assert pins(board, "bucket") == {("task_text", digest), ("task_description", digest)}
    assert pins(board, other.task_id) == {("task_text", old.context["description_cas_sha256"])}
    assert audit(board, "task.bucket_append") == ["bucket", "bucket"]
    board.update_task("demo", "bucket", description="")
    assert not pins(board, "bucket")


@pytest.mark.parametrize("limits", [
    {"max_paths": 1}, {"max_acceptance": 1}, {"max_domains": 1},
])
def test_overflow_leaves_bucket_and_pins_intact(board, limits):
    original = bucket(board, owned_paths=("src/a",), acceptance=("first",), description="original")
    old_pins = pins(board, "bucket")
    assert append(board, new_paths=("tests/b",), new_acceptance=("next",), priority=5,
                  append_description="more", source_meta={"id": 2}, **limits) is None
    assert board.get("demo", "bucket") == original
    assert pins(board, "bucket") == old_pins
    assert audit(board, "task.bucket_append") == []


def test_bucket_text_limit_preserves_original_and_missing_cas_fails_closed(board):
    original = bucket(board, description="x" * MAX_TASK_TEXT_CHARS)
    assert append(board, append_description="overflow") is None
    with board.db.write() as conn:
        conn.execute("DELETE FROM cas_pins WHERE owner_id = 'demo:bucket:description'")
    with pytest.raises(ConflictError, match="missing description"):
        append(board, append_description="retry")
    assert board.get("demo", "bucket") == original


def test_bucket_selection_by_project_key_priority_age_and_eligibility(board):
    bucket(board, "foreign", project="other", priority=1)
    bucket(board, "claimed", priority=1)
    board.claim_task("demo", "claimed", owner_thread="worker", harness="codex")
    bucket(board, "fenced", priority=1)
    board.update_task_context("demo", "fenced", {"delivery_fence": {"operation_id": "op", "expires_at": 500}})
    bucket(board, "child", priority=1)
    board.update_task_context("demo", "child", {"consolidated_into": "parent"})
    bucket(board, "wrong-key", priority=1)
    board.update_task_context("demo", "wrong-key", {"consolidation_bucket": "other"})
    bucket(board, "later", priority=20, now=3)
    bucket(board, "oldest", priority=50, now=1)
    bucket(board, "first", priority=20, now=2)
    assert append(board, now=50, new_acceptance=("test",), max_acceptance=1).task_id == "first"
    assert append(board, now=51).task_id == "later"
    assert append(board, now=501).task_id == "fenced"


def test_concurrent_appends_do_not_lose_text_or_overfill(board):
    bucket(board)
    def submit(i):
        return append(board, new_paths=(f"src/{i}",), append_description=str(i), source_meta={"i": i}, max_paths=3)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(submit, range(6)))
    accepted = [i for i, result in enumerate(results) if result is not None]
    stored = board.get("demo", "bucket")
    assert len(accepted) == 3
    assert sorted(source["i"] for source in stored.context["merged_sources"]) == accepted
    assert sorted(map(int, board.read_task_text("demo", "bucket", "description")["text"].split("\n\n---\n\n"))) == accepted
    assert stored.context["consolidation_open"] is False


def test_planner_filters_partitions_and_builds_executable_plan(board):
    add(board, "upstream")
    board.complete_task("demo", "upstream")
    add(board, "gate-proposal", context={"source": "acceptance_proposal", "goal_alignment": {"track": "goal"}},
        owned_paths=("src/lib/io/reader",), acceptance=("reads",), priority=20, depends_on=("upstream",))
    add(board, "explicit-gate", labels=("review:followup",), owned_paths=("src/lib/io/writer",))
    add(board, "blocker", context={"source": "rework_followup", "goal_alignment": {"blocks_goal_tasks": ["target"]}},
        owned_paths=("src/lib/io/writer",))
    add(board, "after", labels=("post-gate", "review:out-of-scope"), owned_paths=("src/lib/io/reader",))
    add(board, "proposal", context={"source": "acceptance_proposal"}, owned_paths=("src/lib/io/writer",))
    for tid in ("plain", "not-ready", "claimed", "fenced", "nested", "existing-umbrella"):
        add(board, tid, owned_paths=("src/lib/io/reader",))
    board.block_task("demo", "not-ready", reason="wait")
    board.claim_task("demo", "claimed", owner_thread="worker", harness="codex")
    board.update_task_context("demo", "fenced", {"delivery_fence": {"operation_id": "f", "expires_at": 1e12}})
    board.update_task_context("demo", "nested", {"consolidated_into": "parent"})
    board.update_task_context("demo", "existing-umbrella", {"consolidated_children": []})
    options = {"gate_task_ids": {"explicit-gate"}}
    plan = board.plan_consolidation("demo", **options)
    gate, ordinary = plan
    assert gate["is_gate"] is True
    assert set(gate["member_task_ids"]) == {"gate-proposal", "blocker", "explicit-gate"}
    assert gate["cluster"] == "src/lib/io"
    assert gate["depends_on"] == ["upstream"]
    assert gate["priority"] == 20
    assert "reads" in gate["acceptance"]
    assert ordinary["is_gate"] is False
    assert set(ordinary["member_task_ids"]) == {"after", "proposal"}
    assert board.consolidate_tasks("demo", dry_run=True, **options) == {
        "dry_run": True, "groups": plan, "created_tasks": [], "consolidated_member_ids": [],
    }
    assert board.plan_consolidation("demo", task_ids=[]) == []
    explicit = board.plan_consolidation("demo", task_ids=[
        "plain", "not-ready", "claimed", "fenced", "nested", "existing-umbrella", "proposal",
    ])
    assert len(explicit) == 1 and set(explicit[0]["member_task_ids"]) == {"plain", "proposal"}


def test_pathless_semantic_groups_exclude_metadata_and_use_semantic_ids(board):
    for tid, category in (("review-a", "storage"), ("review-b", "storage"), ("review-c", "parser")):
        add(board, tid, labels=("review:followup", "priority:P2", "post-gate", category))
    for tid in ("DATA-21", "DATA-22"):
        add(board, tid, owned_paths=(f"src/{tid}",), context={"source": "acceptance_proposal"})
    plan = board.plan_consolidation("demo")
    assert {frozenset(g["member_task_ids"]) for g in plan} == {
        frozenset(("review-a", "review-b")), frozenset(("DATA-21", "DATA-22")),
    }


def test_overlarge_candidates_excluded_and_group_limits_respected(board):
    paths = tuple(f"src/lib/io/{n}" for n in range(6))
    for tid, owned, ac in (
        ("a", paths[:2], ("a1", "a2")),
        ("b", paths[1:3], ("b",)),
        ("c", paths[3:4], ("c",)),
        ("too-many-paths", paths, ()),
        ("too-many-domains", ("src/x", "tests/x", "docs/x"), ()),
        ("too-many-items", paths[:1], ("duplicate",) * 4),
    ):
        add(board, tid, owned_paths=owned, acceptance=ac, labels=("area:io", "review:followup"))
    plan = board.plan_consolidation("demo", max_paths=3, max_domains=2, max_items=3)
    assert len(plan) == 1
    assert plan[0]["member_task_ids"] == ["a", "b"]
    assert plan[0]["owned_paths"] == list(paths[:3])
    assert plan[0]["acceptance"] == ["a1", "a2", "b"]
    assert not board.plan_consolidation("demo", max_items=0, min_group_size=1)
    assert not board.plan_consolidation("demo", max_paths=3, max_items=3, min_group_size=3)


def consolidate_pair(board):
    add(board, "gh-12", owned_paths=("src/lib/io/input",), labels=("area:io",))
    add(board, "part", owned_paths=("src/lib/io/output",), labels=("area:io",))
    result = board.consolidate_tasks("demo", task_ids=["gh-12", "part"],
                                     prefix_rules=iter([{"label": "area:io", "prefix": "IO"}]))
    umbrella, = result["created_tasks"]
    assert umbrella["task_id"].startswith("IO-")
    assert umbrella["context"]["source"] == "consolidation"
    assert {c["task_id"] for c in umbrella["context"]["consolidated_children"]} == {"gh-12", "part"}
    assert set(result["consolidated_member_ids"]) == set(audit(board, "task.consolidate")) == {"gh-12", "part"}
    for tid in result["consolidated_member_ids"]:
        child = board.get("demo", tid)
        assert child.state == "blocked" and child.defer_until is None
        assert child.blocked_reason == f"consolidated_into:{umbrella['task_id']}"
        assert child.context["consolidated_into"] == umbrella["task_id"]
    return umbrella["task_id"]


@pytest.mark.parametrize("settle", [False, True])
def test_completion_propagates_summary_github_intent_and_unlocks_dependents(board, settle):
    umbrella = consolidate_pair(board)
    for tid, deps in (("one", ("gh-12",)), ("both", ("gh-12", "part")), ("parent-only", (umbrella,))):
        assert add(board, tid, depends_on=deps).state == "pending"
    board.mark_awaiting_acceptance("demo", umbrella)
    assert board.get("demo", "both").state == "pending"
    summary = {"revision": "abc"}
    if settle:
        result = board.settle_pending_merged_task("demo", umbrella, operation_id="settlement", target_state="done",
                                                summary=summary, queue_github_close=True)
        unblocked = result["unblocked"]
    else:
        _, unblocked = board.complete_task("demo", umbrella, summary=summary, queue_github_close=True)
    assert set(unblocked) == {"one", "both", "parent-only"}
    for tid in ("gh-12", "part"):
        child = board.get("demo", tid)
        assert child.state == "done" and child.blocked_reason is None
        assert child.context["completion_summary"] == {**summary, "completed_via_consolidation": umbrella}
    assert board.get("demo", "gh-12").context["github_pending_close"]["close_issue"] is True
    assert board.complete_task("demo", umbrella)[1] == []
    assert sorted(audit(board, "task.complete_consolidated")) == ["gh-12", "part"]


def test_unblock_guard_forced_detach_and_terminal_parent(board):
    umbrella = consolidate_pair(board)
    with pytest.raises(ConflictError, match=f"consolidated into {umbrella}"):
        board.unblock_task("demo", "gh-12")
    child = board.unblock_task("demo", "gh-12", force_unconsolidate=True)
    assert child.state == "ready" and "consolidated_into" not in child.context
    assert [c["task_id"] for c in board.get("demo", umbrella).context["consolidated_children"]] == ["part"]
    board.update_task_context("demo", "part", {"delivery_fence": {"operation_id": "foreign", "expires_at": 100}})
    board.complete_task("demo", umbrella, now=50, operation_id="ours")
    assert board.get("demo", "gh-12").state == "ready"
    assert board.get("demo", "part").state == "blocked"
    restored = board.unblock_task("demo", "part", now=101)
    assert restored.state == "ready" and "consolidated_into" not in restored.context
    assert board.get("demo", umbrella).context["consolidated_children"] == []


def test_cancel_restores_children_according_to_current_deps(board):
    umbrella = consolidate_pair(board)
    add(board, "new-dep")
    board.update_task("demo", "part", depends_on=["new-dep"])
    board.cancel_task("demo", umbrella, reason="reschedule")
    assert board.get("demo", "gh-12").state == "ready"
    assert board.get("demo", "part").state == "pending"
    for tid in ("gh-12", "part"):
        child = board.get("demo", tid)
        assert child.blocked_reason is None and "consolidated_into" not in child.context
    assert sorted(audit(board, "task.unconsolidate_on_cancel")) == ["gh-12", "part"]
    assert board.complete_task("demo", "new-dep")[1] == ["part"]


def test_backpressure_and_critical_path_order(board):
    for tid in ("ordinary", "one", "many", "deep", "explicit"):
        add(board, tid, priority=40, context={"goal_alignment": {"blocks_goal_tasks": ["goal"]}} if tid == "explicit" else {})
    add(board, "urgent", priority=15)
    add(board, "rework", priority=100, context={"rework_priority": True})
    add(board, "waiting", priority=5)
    board.mark_awaiting_acceptance("demo", "waiting")
    for child, deps in (("single", ("one",)), ("m1", ("many",)), ("m2", ("many",)),
                        ("middle", ("deep",)), ("goal", ("middle",))):
        add(board, child, depends_on=deps, context={"goal_alignment": {"track": "goal"}} if child == "goal" else {})
    board.block_task("demo", "middle", reason="wait")
    def selected(**kwargs):
        return [t.task_id for t in board.next_ready_tasks("demo", limit=20, **kwargs)]
    normal = ["rework", "deep", "explicit", "urgent", "many", "one", "ordinary"]
    assert selected() == selected(max_awaiting_acceptance=0) == selected(max_awaiting_acceptance=2) == normal
    assert selected(max_awaiting_acceptance=1) == normal[:-1]
    assert selected(max_awaiting_acceptance=1, urgent_priority_cutoff=14) == ["rework", "deep", "explicit", "many", "one"]
    add(board, "foreign", project="other", priority=40)
    assert [t.task_id for t in board.next_ready_tasks("other", max_awaiting_acceptance=1)] == ["foreign"]


def test_planner_enforces_union_bounds_and_small_task_semantic_fallback(board):
    add(board, "small", owned_paths=("src/a", "tests/b"), labels=("area:io",))
    add(board, "different-domain", owned_paths=("docs/c",), labels=("area:io",))
    pair = ["small", "different-domain"]
    assert not board.plan_consolidation("demo", task_ids=pair, max_domains=2)
    assert not board.plan_consolidation("demo", task_ids=pair, max_domains=3, max_paths=2)
    assert len(board.plan_consolidation("demo", task_ids=pair, max_domains=3, max_paths=3)) == 1
    add(board, "large", owned_paths=tuple(f"src/{n}" for n in range(5)), labels=("area:io",))
    assert not board.plan_consolidation("demo", task_ids=["large", "small"], max_paths=7)
    add(board, "nested-path", owned_paths=("src/a/b/c",))
    assert len(board.plan_consolidation("demo", task_ids=["small", "nested-path"])) == 1


def test_changed_member_rolls_back_all_groups(board, monkeypatch):
    ids = ["a1", "a2", "b1", "b2"]
    for tid in ids:
        add(board, tid, owned_paths=(f"src/code/{tid[0]}/file",))
    stage = board.prepare_task

    def claim_after_planning(spec):
        prepared = stage(spec)
        if spec.context["consolidated_children"][0]["task_id"] == "b1":
            board.claim_task("demo", "b1", owner_thread="other-worker", harness="codex")
        return prepared

    monkeypatch.setattr(board, "prepare_task", claim_after_planning)
    with pytest.raises(ConflictError, match="b1"):
        board.consolidate_tasks("demo", task_ids=ids)
    assert {t.task_id: t.state for t in board.list_tasks("demo")} == {
        "a1": "ready", "a2": "ready", "b1": "claimed", "b2": "ready",
    }
    assert audit(board, "task.consolidate") == []
    assert sorted(audit(board, "task.add")) == ids
    assert len(board.active_leases("demo")) == 1


def test_cascade_checks_child_backlink_terminal_state_and_lease_ownership(board):
    ids = ["active", "cancelled", "done", "moved"]
    for tid in ids:
        add(board, tid, owned_paths=("src/shared",))
    with board.db.write() as conn:
        conn.execute("INSERT INTO path_leases VALUES ('demo', 'src/shared', 'active', 'stale', 1)")
    umbrella = board.consolidate_tasks("demo", task_ids=ids)["created_tasks"][0]["task_id"]
    assert not board.active_leases("demo")
    board.cancel_task("demo", "cancelled")
    board.complete_task("demo", "done", summary={"individual": True})
    board.update_task_context("demo", "moved", {"consolidated_into": "different-parent"})
    with board.db.write() as conn:
        conn.execute("INSERT INTO path_leases VALUES ('demo', 'src/shared', 'active', 'stale', 2)")
        conn.execute("INSERT INTO path_leases VALUES ('demo', 'src/shared', 'moved', 'other-owner', 2)")
    board.complete_task("demo", umbrella)
    assert audit(board, "task.complete_consolidated") == ["active"]
    assert board.get("demo", "cancelled").state == "cancelled"
    assert board.get("demo", "done").context["completion_summary"] == {"individual": True}
    assert board.get("demo", "moved").state == "blocked"
    assert [entry["task_id"] for entry in board.active_leases("demo")] == ["moved"]


def test_goal_and_critical_path_precede_normal_backlog_tasks(board):
    add(board, "early", priority=30, now=1)
    add(board, "late", priority=30, now=2)
    add(board, "goal", priority=30, now=3, context={"goal_alignment": {"track": "goal"}})
    add(board, "urgent", priority=10, now=4)
    assert [t.task_id for t in board.next_ready_tasks("demo")] == ["goal", "urgent", "early", "late"]


def test_rework_is_excluded_from_all_consolidation_entry_points(board):
    cases = {
        "count": {"review_reject_count": "1"},
        "locked": {"locked_rework_findings": ["regression"]},
        "feedback": {"review_feedback": {"verdict": "reject"}},
        "last": {"last_acceptance_review": {"verdict": "reject"}},
        "infra": {"last_acceptance_review": {"verdict": "reject", "infra_retryable": True}},
        "pass": {"review_feedback": {"verdict": "pass"}},
    }
    for tid, ctx in cases.items():
        bucket(board, tid, owned_paths=("src/shared",), labels=("review:followup",))
        board.update_task_context("demo", tid, ctx)
    expected = ["infra", "pass"]
    for selection in (None, list(cases)):
        group, = board.plan_consolidation("demo", task_ids=selection)
        assert group["member_task_ids"] == expected
    assert append(board, append_description="new work").task_id == "infra"
    assert board.consolidate_tasks("demo", task_ids=list(cases))["consolidated_member_ids"] == expected
    assert append(board, append_description="more work") is None




def test_worklog_bounds_concurrent_appends_and_preserves_audit_and_contract(board):
    body = "Task contract"
    add(board, "log", description=body)
    claim = board.claim_task("demo", "log", owner_thread="worker", harness="codex")
    def note(text):
        return board.append_task_note("demo", "log", text=text, actor="worker", now=20)
    short = note("短" * 512)
    assert short == {"note_id": short["note_id"], "at": 20, "actor": "worker", "kind": "note",
                     "summary": "短" * 512, "cas_sha256": None, "bytes": 1536}
    long = note("长" * 513)
    assert long["summary"] == "长" * 512 and long["bytes"] == 1539
    assert board.cas.get_text(long["cas_sha256"]) == "长" * 513
    with ThreadPoolExecutor(max_workers=4) as pool:
        entries = list(pool.map(note, [f"Update {i}" for i in range(30)]))
    task = board.get("demo", "log")
    assert sorted(n["note_id"] for n in task.context["worklog"]) == sorted(n["note_id"] for n in entries)
    log = board.db.list_audit("demo", action="task.note")
    assert len(log) == 32 and log[-2]["diff"] == long
    assert long["cas_sha256"] in board.db.active_cas_digests()
    assert task.context["spec_rev"] == claim.context["claim_spec_rev"] == 1
    assert board.read_task_text("demo", "log", "description")["text"] == body


def test_reviewed_first_pass_and_strict_expansion_use_review_and_edit_evidence(board):
    now = 1_000_000
    recent = {"recent_commits": [{"landed_at": now}]}
    for tid, ctx in {
        "pending": recent,
        "infra": {**recent, "last_acceptance_review": {"verdict": "reject", "infra_retryable": True}},
        "invalid": {**recent, "last_acceptance_review": {"verdict": "unknown"}},
        "passed": {"last_acceptance_review": {"verdict": "pass", "at": now}},
        "legacy-reject": {"review_feedback": {"verdict": "reject"}},
        "human": {"last_acceptance_review": {"verdict": "needs_human", "at": now}},
    }.items():
        add(board, tid, context=ctx, now=now)
    board.mark_awaiting_acceptance("demo", "pending", now=now)
    add(board, "old")
    board.complete_task("demo", "old", now=1)
    for tid in ("expand", "narrow"):
        add(board, tid, owned_paths=("src",), context={"review_reject_count": 1, "first_reject_at": now})
        board.update_task("demo", tid, owned_paths=("src", "tests"), now=now - 2)
        board.update_task("demo", tid, owned_paths=("src", "tests", "docs"), now=now)
        board.update_task("demo", tid, owned_paths=("src/pkg",), now=now + 1)
    board.update_task("demo", "expand", owned_paths=("src/pkg", "lib"), now=now + 2)
    metrics = board.progress_summary("demo", now=now + 3)["rework_metrics"]
    for window, reviewed, first_pass, rate in [("all_time", 5, 1, 20.0), ("last_7d", 5, 1, 20.0)]:
        m = metrics[window]
        assert m["completed_without_review"] == (1 if window == "all_time" else 0)
        assert (m["reviewed_tasks"], m["reviewed_first_pass_count"], m["reviewed_first_pass_rate"]) == (
            reviewed, first_pass, rate,
        )
        assert (m["strict_post_reject_path_expansion_count"], m["strict_post_reject_path_expansion_rate"]) == (1, 33.3)
        assert (m["rework_path_expansion_count"], m["rework_path_expansion_rate"]) == (2, 100.0)
