"""One impact rule across development, remote candidate review and post-land acceptance."""
from concurrent.futures import ThreadPoolExecutor
import time

import pytest

from dcp.cli import acceptance
from dcp.cli.client import _LocalAppClient
from dcp.core import ConflictError, TaskSpec
from test_acceptance_concurrency_resume import _make_cli_args
from test_pre_land_remote_pull import claim, post, queue, reviewer_accounts, seed_job
from test_reviewer_token_efficiency import install_reviewer, result


def configure(app, enabled=True):
    spec = app.projects.get("demo").spec
    spec.config["tasks"] = {"impact_scheduling": enabled}
    app.projects.update_config(spec)
    assert app.projects.get("demo").spec.config["tasks"]["impact_scheduling"] == enabled


def graph(app, now):
    board = app.tasks
    def add(tid, deps=(), goal=False, priority=50, age=10, rework=False):
        ctx = {}
        if goal:
            ctx["goal_alignment"] = {"track": "goal"}
        if rework:
            ctx["rework_priority"] = True
        board.add_task("demo", TaskSpec(tid, tid, context=ctx, depends_on=deps, priority=priority,
                                       owned_paths=(f"src/{tid}.py",)), now=now-age)
    add("ordinary", priority=20)
    add("repair", rework=True, priority=75, age=1000)
    add("multi")
    add("missing")
    add("critical", priority=80)
    add("inactive")
    add("done")
    board.complete_task("demo", "done", now=now)
    add("ship", ("critical", "done"), goal=True)
    for i in range(8):
        add(f"wide-{i}", ("multi", "missing"), goal=True)
    add("external", ("inactive",), goal=True)
    board.block_task("demo", "external", block_kind="external_wait", reason="waiting for external evidence")


@pytest.mark.parametrize("flag", [False, "true", 1, None, True])
def test_ready_mode_filter_impact_and_live_reservations(queue, flag, monkeypatch):
    from dcp.core.tasks import leases
    configure(queue, flag)
    now = 10000
    graph(queue, now)
    monkeypatch.setattr(leases.time, "time", lambda: now)
    board = queue.tasks
    tasks = board.next_ready_tasks("demo", limit=10)
    assert tasks[0].task_id == ("critical" if flag is True else "repair")
    if flag is not True:
        assert all("scheduling" not in task.context for task in tasks)
        return
    reasons = {t.task_id: t.context["scheduling"] for t in tasks}
    assert reasons["critical"]["reason"] == "last_goal_prerequisite"
    assert reasons["critical"]["goal_unlocks"] == reasons["critical"]["direct_unlocks"] == 1
    assert reasons["multi"]["direct_unlocks"] == reasons["inactive"]["direct_unlocks"] == 0
    assert "scheduling" not in board.get("demo", "critical").context
    board.add_task("demo", TaskSpec("holder", "Holder", owned_paths=("src/critical.py",)))
    board.claim_task("demo", "holder", owner_thread="someone", harness="human")
    assert "critical" not in [t.task_id for t in board.next_ready_tasks("demo", limit=20)]
    with pytest.raises(ConflictError):
        board.claim_task("demo", "critical", owner_thread="late", harness="human")


def test_ordinary_aging_and_stable_tie_break(queue, monkeypatch):
    from dcp.core.tasks import leases
    configure(queue)
    now = 20000
    graph(queue, now)
    for tid in ("fair-b", "fair-a"):
        queue.tasks.add_task("demo", TaskSpec(tid, tid), now=now-3601)
    monkeypatch.setattr(leases.time, "time", lambda: now)
    tasks = queue.tasks.next_ready_tasks("demo", limit=3)
    assert [t.task_id for t in tasks] == ["fair-a", "fair-b", "critical"]
    assert tasks[0].context["scheduling"]["reason"] == "aged"


def test_review_respects_author_lane_and_deadline_before_impact(queue):
    now = time.time()
    configure(queue)
    graph(queue, now)
    seed_job(queue, "0"*64, task_id="ordinary", mode="gated", created_at=now-1800)
    seed_job(queue, "1"*64, task_id="critical", mode="gated", created_at=now-20, authors=["author"])
    seed_job(queue, "2"*64, task_id="multi", mode="gated", created_at=now-60, queue_deadline=now-1)
    seed_job(queue, "3"*64, task_id="ship", mode="shadow", created_at=now-3700)
    accounts = reviewer_accounts(queue)
    def take(name):
        return post(queue, "/claim", {"worker_id": "remote"}, headers=accounts[name])
    assert take("author")["job"]["task_id"] == "ordinary"
    receipt = take("reviewer")
    assert receipt["job"]["task_id"] == "critical"
    assert receipt["scheduling"]["reason"] == "last_goal_prerequisite"
    assert take("reviewer")["job"]["task_id"] == "ship"
    assert take("reviewer")["claimed"] is False


def test_concurrent_review_claim_and_outside_writer_packet_reads(queue, monkeypatch):
    now = time.time()
    configure(queue)
    graph(queue, now)
    seed_job(queue, "4"*64, task_id="ordinary", mode="gated", created_at=now-600)
    seed_job(queue, "5"*64, task_id="critical", mode="gated", created_at=now-50, detail="x"*4000)
    reads = []
    get = queue.db.cas.get_json
    def check(*args, **kwargs):
        reads.append(getattr(queue.db._scope, "after_commit", None) is not None)
        return get(*args, **kwargs)
    monkeypatch.setattr(queue.db.cas, "get_json", check)
    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(lambda _: claim(queue), range(3)))
    jobs = [r["job"] for r in results if r["claimed"]]
    assert sorted(j["task_id"] for j in jobs) == ["critical", "ordinary"]
    assert reads and not any(reads)


def test_review_prioritizes_last_prerequisite_over_older_work(queue):
    now = time.time()
    configure(queue)
    graph(queue, now)
    seed_job(queue, "6"*64, task_id="repair", mode="gated", created_at=now-1000)
    seed_job(queue, "7"*64, task_id="critical", mode="gated", created_at=now-10)
    assert claim(queue)["job"]["task_id"] == "critical"


def test_automatic_acceptance_uses_only_eligible_impacts(queue, tmp_path, monkeypatch):
    configure(queue)
    now = time.time()
    graph(queue, now)
    for tid, age in (("repair", 1000), ("ordinary", 500), ("critical", 10), ("multi", 1200)):
        queue.tasks.mark_awaiting_acceptance("demo", tid, summary={"commit_sha": "a"*40}, now=now-age)
    queue.tasks.update_task_context("demo", "repair", {"rework_priority": True})
    queue.tasks.update_task_context("demo", "multi", {"labels": ["acceptance:manual"]})
    snapshot = queue._acceptance_status_dict("demo")
    assert set(snapshot["trigger"]["task_ids"]) == {"repair", "ordinary", "critical"}
    assert set(snapshot["trigger"]["scheduling"]) == {"repair", "ordinary", "critical"}
    install_reviewer(monkeypatch, lambda profile, tids, prompt: [result(tid, "pass") for tid in tids])
    rc, response = acceptance._run_single_acceptance_batch(
        project_id="demo", args=_make_cli_args(tmp_path, max_tasks=1), client=_LocalAppClient(queue))
    assert rc == 0, response
    assert queue.tasks.get("demo", "critical").state == "done"
    for tid in ("ordinary", "multi", "repair"):
        assert queue.tasks.get("demo", tid).state == "awaiting_acceptance"


def test_large_queue_selection_has_constant_query_count_and_bounded_window(queue):
    from dcp.server.services.pre_land_selection import _pick, _WINDOW
    configure(queue)
    now = time.time()
    graph(queue, now)
    seed_job(queue, "0"*64, task_id="ordinary", created_at=now-100)
    def select():
        trace = []
        with queue.db.read() as conn:
            conn.set_trace_callback(trace.append)
            try:
                row, facts = _pick(conn, "demo", None, True, now)
            finally:
                conn.set_trace_callback(None)
        return row["task_id"], facts, [q for q in trace if q.startswith("SELECT")]
    first, _, small = select()
    assert first == "ordinary"
    for index in range(1, _WINDOW * 3):
        tid = "critical" if index == _WINDOW else f"item-{index}"
        seed_job(queue, f"{index:064x}", task_id=tid, created_at=now-100+index)
    winner, _, large = select()
    assert winner == "ordinary"  # critical is outside this lane's first window
    assert len(large) == len(small) == 3
    with queue.db.read() as conn:
        plans = [" ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + q)) for q in large]
    assert "idx_pre_land_claim" in plans[0]
    assert "idx_tasks_state" in plans[2] and "SEARCH parent" in plans[2]


def test_review_refreshes_selection_when_a_gated_job_arrives_during_staging(queue, monkeypatch):
    configure(queue)
    graph(queue, time.time())
    seed_job(queue, "9"*64, task_id="critical", mode="shadow")
    before = queue.db.packed_write
    def on_prepare(job):
        monkeypatch.setattr(queue.db, "packed_write", before)
        seed_job(queue, "a"*64, task_id="ordinary", mode="gated")
        return before(job)
    monkeypatch.setattr(queue.db, "packed_write", on_prepare)
    assert claim(queue)["job"]["task_id"] == "ordinary"
    assert claim(queue)["job"]["task_id"] == "critical"


def test_waiting_for_signoff_and_backoff_stay_outside_scheduling(queue):
    configure(queue)
    graph(queue, time.time())
    for tid in ("ordinary", "critical", "multi"):
        queue.tasks.mark_awaiting_acceptance("demo", tid, summary={"commit_sha": "b"*40})
    queue.tasks.update_task_context("demo", "critical", {"human_signoff_pending": {"id": "decision"}})
    queue.tasks.update_task_context("demo", "multi", {"acceptance_infra_backoff": {"next_review_after": time.time()+100}})
    status = queue._acceptance_status_dict("demo")
    assert set(status["trigger"]["scheduling"]) == {"ordinary"}
    assert "critical" in status["trigger"]["manual_task_ids"]
    assert "multi" in status["trigger"]["backoff_task_ids"]


def test_single_aged_request_keeps_a_slot_in_multi_task_acceptance(queue):
    from dcp.core.tasks.scheduling import impacts
    now = 5000
    graph(queue, now)
    tasks = [{"task_id": tid, "updated_at": now-1200, "context": {"rework_priority": tid != "repair"}}
             for tid in ("ordinary", "repair", "critical")]
    with queue.db.read() as conn:
        facts = impacts(conn, "demo", {t["task_id"]: t["updated_at"] for t in tasks}, now)
    selected = acceptance.select_acceptance_batch_tasks(tasks, batch_size=2, now=now, impacts=facts)
    assert [t["task_id"] for t in selected] == ["critical", "repair"]
