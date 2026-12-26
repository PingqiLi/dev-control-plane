"""Real task-linked Land, with no editor hooks and no pre-recorded path observations."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from urllib.parse import quote

import pytest

from dcp.core import StateDB, TaskSpec
from dcp.server import ControlPlaneApp, WorkerPool
from test_batch2_p1_reliability import request
from test_land_fencing import _git, _init_bare_and_work, _push_branch_commit
from test_path_scope_option_c import _land, _setup_app

SHARED = "src/shared.py"
ORIGINAL = "value = 0\n" + "# separate changes\n" * 12 + "enabled = False\n"
UPDATED = ORIGINAL.replace("value = 0", "value = 21")


class Delivery:
    def __init__(self, root):
        self.bare, self.work, initial = _init_bare_and_work(root)
        self.base = _push_branch_commit(self.work, initial, "main", {
            "src/left.py": "left = 0\n", "src/right.py": "right = 0\n", SHARED: ORIGINAL,
            "src/remove.py": "old = 1\n", "protected/info.py": "data = 'protected source'\n" * 10,
        }, "initial files")
        self.app = _setup_app(root, self.bare, extra_cfg={
            "tasks": {"path_mode": "adaptive"}, "protected_paths": ["protected"],
        })

    def claim(self, tid, *paths):
        self.app.tasks.add_task("demo", TaskSpec(tid, tid, owned_paths=paths))
        result = request(self.app, "POST", f"tasks/{tid}/claim", {"owner_thread": tid, "harness": "codex"})
        assert result.status == 200, result.body
        return self.app.tasks.get("demo", tid)

    def release(self, task, *paths):
        result = request(self.app, "POST", f"tasks/{task.task_id}/release-paths",
                         {"claim_token": task.claim_token, "paths": list(paths)})
        assert result.status == 200, result.body

    def commit(self, branch, files):
        return _push_branch_commit(self.work, self.base, branch, files, branch)

    def submit(self, task, head, **extra):
        result = _land(self.app, task, head, **extra)
        assert result.status == 202, result.body
        return result.body["operation"]["operation_id"]

    def run(self, oid):
        assert WorkerPool(self.app).run_once(run_maintenance=False, project_id="demo", operation_id=oid)
        operation = self.app.ops.get("demo", oid)
        result = request(self.app, "GET", "operations/" + quote(oid, safe=""))
        assert result.status == 200 and result.body["operation"] == operation.to_dict()
        return operation

    def tip(self):
        return _git(self.bare, "rev-parse", "main")

    def counts(self):
        with self.app.db.read() as conn:
            return tuple(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                         for table in ("verification_runs", "pre_land_records", "merge_intents"))

    def waiting(self, *, late=False):
        if not late:
            holder = self.claim("A", "src/left.py", SHARED)
        waiter = self.claim("B", "src/right.py")
        head = self.commit("right", {"src/right.py": "right = 1\n", SHARED: UPDATED})
        oid = self.submit(waiter, head)
        if late:
            holder = self.claim("A", "src/left.py", SHARED)
        op = self.run(oid)
        assert op.state == "queued", (op.error, op.result)
        assert op.worker_id is None and op.lease_until is None and not op.claim_token
        assert op.result["path_conflict"]["holder_task_id"] == "A"
        assert op.result["path_wait"]["status"] == "waiting"
        assert op.result["path_wait"]["commit_sha"] == head
        assert waiter.claim_token not in json.dumps(op.result) and holder.claim_token not in json.dumps(op.result)
        assert self.counts() == (0, 0, 0) and self.tip() == self.base
        current = self.app.tasks.get("demo", "B")
        assert current.state == "claimed" and current.claim_token == waiter.claim_token
        assert current.failure_count == 0 and not current.context.get("review_reject_count")
        assert not current.depends_on and current.planned_paths == waiter.planned_paths
        assert not current.context.get("delivery_fence")
        assert self.submit(waiter, head) == oid and len(self.app.ops.list(project_id="demo")) == 1
        return holder, waiter, oid


@pytest.fixture
def delivery(tmp_path):
    case = Delivery(tmp_path)
    try:
        yield case
    finally:
        case.app.db.close()


@pytest.mark.parametrize("plan", [(), ("src/right.py",)])
def test_no_hook_expansion_is_verified_from_git_without_editing_the_plan(delivery, plan):
    d = delivery
    task = d.claim("B", *plan)
    files = {f"feature/part{i}.py": f"n = {i}\n" for i in range(10)}
    files.update({SHARED: UPDATED, "src/right.py": "right = 1\n", "tests/test_use.py": "assert True\n"})
    d.commit("feature", files)
    _git(d.work, "mv", "src/left.py", "feature/moved.py")
    _git(d.work, "rm", "src/remove.py")
    _git(d.work, "commit", "-m", "rename and delete")
    _git(d.work, "push", "origin", "feature")
    head = _git(d.work, "rev-parse", "HEAD")
    assert d.app.tasks.path_observations("demo", "B")["revision"] == 0
    # Stale client hints cannot narrow what the server checks.
    oid = d.submit(task, head, changed_files=["src/right.py"], added_files=[])
    operation = d.run(oid)
    assert operation.state == "succeeded", operation.error
    assert d.tip() == operation.result["merge"]["new_head_sha"]
    assert _git(d.bare, "rev-parse", "main^{tree}") == _git(d.bare, "rev-parse", head + "^{tree}")
    done = d.app.tasks.get("demo", "B")
    assert done.state == "done" and done.owned_paths == plan and not d.app.tasks.active_leases("demo")
    assert done.context["spec_rev"] == task.context["spec_rev"]
    summary = done.context["completion_summary"]
    assert summary["changed_files_complete"] and summary["commit_sha"] == d.tip()
    assert set(summary["changed_files"]) == set(files) | {"src/left.py", "feature/moved.py", "src/remove.py"}
    assert summary["path_operation_id"] == oid and d.counts()[0] >= 1


def test_wait_survives_restart_and_rechecks_a_new_holder_before_verification(delivery):
    d = delivery
    holder, _, oid = d.waiting(late=True)
    db_path = d.app.db.path
    d.app.db.close()
    d.app = ControlPlaneApp(StateDB(db_path))
    d.release(holder, SHARED)
    assert d.app.ops.get("demo", oid).result["path_wait"]["status"] == "ready"
    third = d.claim("C", SHARED)
    wait_again = d.run(oid)
    assert wait_again.state == "queued" and wait_again.result["path_conflict"]["holder_task_id"] == "C"
    assert d.counts() == (0, 0, 0) and d.tip() == d.base
    d.release(third, SHARED)
    finished = d.run(oid)
    assert finished.state == "succeeded" and finished.attempts == 3, finished.error
    assert _git(d.bare, "show", "main:" + SHARED) == UPDATED.strip()
    assert not WorkerPool(d.app).run_once(run_maintenance=False)
    assert d.counts()[2] == 1 and d.app.tasks.get("demo", "A").reserved_paths == ("src/left.py",)


@pytest.mark.parametrize("content_conflict", [False, True])
def test_holder_lands_first_and_waiter_uses_current_target(delivery, content_conflict):
    d = delivery
    holder, waiter, oid = d.waiting()
    changed = ORIGINAL.replace("value = 0", "value = 42") if content_conflict else ORIGINAL.replace("False", "True")
    other = d.commit("left", {"src/left.py": "left = 1\n", SHARED: changed})
    upstream = d.run(d.submit(holder, other))
    assert upstream.state == "succeeded", upstream.error
    tip = d.tip()
    assert tip != d.base
    before = d.counts()
    result = d.run(oid)
    if content_conflict:
        assert result.state == "failed" and result.result["error_code"] == "merge_conflict"
        assert result.result["conflict_paths"] == [SHARED] and result.result["base_sha"] == tip
        assert d.app.tasks.get("demo", "B").claim_token == waiter.claim_token
        assert d.tip() == tip and before == d.counts()
    else:
        assert result.state == "succeeded", result.error
        assert result.result["merge_preview"]["base_sha"] == tip
        assert result.result["merge_preview"]["tree_oid"] == _git(d.bare, "rev-parse", "main^{tree}")
        assert _git(d.bare, "show", "main:" + SHARED) == UPDATED.replace("False", "True").strip()
        assert d.app.tasks.get("demo", "B").context["completion_summary"]["base_sha"] == tip
        assert d.counts()[2] == 2


@pytest.mark.parametrize("event", ["cancel", "reclaim", "spec", "supersede", "policy"])
def test_stale_or_replaced_submission_cannot_resume(delivery, event):
    d = delivery
    holder, waiter, oid = d.waiting()
    board = d.app.tasks
    if event == "cancel":
        outcome = request(d.app, "POST", f"operations/{quote(oid, safe='')}/cancel")
        assert outcome.status == 200
    elif event == "reclaim":
        board.requeue_task("demo", "B", expected_claim_token=waiter.claim_token)
        replacement = board.claim_task("demo", "B", owner_thread="next", harness="codex")
        assert replacement.claim_token != waiter.claim_token
    elif event == "spec":
        updated, _, _ = board.update_task("demo", "B", title="Revised", reason="add requirement")
        board.ack_task_spec("demo", "B", claim_token=waiter.claim_token,
                            expected_rev=updated.context["spec_rev"])
    elif event == "policy":
        project = d.app.projects.get("demo").spec
        project.config["tasks"]["path_mode"] = "strict"
        d.app.projects.update_config(project)
    else:
        head = d.commit("replacement", {"src/right.py": "right = 7\n"})
        assert _land(d.app, waiter, head, claim_token="invalid").status == 409
        assert d.app.ops.get("demo", oid).state == "queued"
        next_oid = d.submit(waiter, head)
        assert next_oid != oid
    d.release(holder, SHARED)
    if event in ("spec", "policy"):
        result = d.run(oid)
        assert result.state == "failed" and not (result.result or {}).get("delivered"), result.error
    else:
        assert d.app.ops.get("demo", oid).state == "cancelled"
        assert not WorkerPool(d.app).run_once(run_maintenance=False, project_id="demo", operation_id=oid)
    assert d.tip() == d.base and d.counts() == (0, 0, 0)
    if event == "supersede":
        assert d.run(next_oid).state == "succeeded"
        assert _git(d.bare, "show", "main:src/right.py") == "right = 7"
        assert _git(d.bare, "show", "main:" + SHARED) == ORIGINAL.strip()
        assert d.counts()[2] == 1


@pytest.mark.parametrize("mode,action", [
    ("strict", "undeclared"), ("read_only", "declared"), ("adaptive", "configuration"),
    ("adaptive", "copy_source"), ("adaptive", "rename_source"),
])
def test_authorization_failures_are_not_queued_as_path_waits(delivery, mode, action):
    d = delivery
    spec = d.app.projects.get("demo").spec
    spec.config["tasks"]["path_mode"] = mode
    d.app.projects.update_config(spec)
    claim = d.claim("B", SHARED if action == "declared" else "src/right.py")
    if action in ("copy_source", "rename_source"):
        _git(d.work, "checkout", "-b", "copy-or-move", d.base)
        target = "src/copied.py"
        if action == "rename_source":
            _git(d.work, "mv", "protected/info.py", target)
        else:
            (d.work / target).write_bytes((d.work / "protected/info.py").read_bytes())
            _git(d.work, "add", target)
        _git(d.work, "commit", "-m", "move protected content")
        _git(d.work, "push", "origin", "copy-or-move")
        head = _git(d.work, "rev-parse", "HEAD")
    else:
        path = "tests/conftest.py" if action == "configuration" else SHARED
        head = d.commit("blocked", {path: "x = 4\n"})
    reply = _land(d.app, claim, head, changed_files=[], added_files=[])
    assert reply.status == 409, reply.body
    assert not d.app.ops.list(project_id="demo")
    assert d.app.tasks.get("demo", "B") == claim
    assert d.tip() == d.base and d.counts() == (0, 0, 0)


def test_released_file_needs_fresh_authority_and_retains_signoff(delivery):
    d = delivery
    spec = d.app.projects.get("demo").spec
    spec.config["review"] = {"signoff": {"human_signoff_paths": [SHARED]}}
    d.app.projects.update_config(spec)
    author = d.claim("A", SHARED)
    d.release(author, SHARED)
    peer = d.claim("B", SHARED)
    head = d.commit("released", {SHARED: UPDATED})
    oid = d.submit(author, head)
    blocked = d.run(oid)
    assert blocked.state == "queued" and blocked.result["path_conflict"]["holder_task_id"] == "B"
    assert d.tip() == d.base and d.counts() == (0, 0, 0)
    cancellation = request(d.app, "POST", "tasks/B/cancel", {"claim_token": peer.claim_token, "reason": "no change"})
    assert cancellation.status == 200
    result = d.run(oid)
    assert result.state == "succeeded", result.error
    assert result.result["task_completion"]["state"] == "awaiting_acceptance"
    assert d.app.tasks.get("demo", "A").state == "awaiting_acceptance"
    assert d.app.tasks.get("demo", "A").planned_paths == (SHARED,)
    assert not d.app.tasks.active_leases("demo")
    assert _git(d.bare, "show", "main:" + SHARED) == UPDATED.strip()


def test_gated_review_is_never_requested_for_a_blocked_path(delivery):
    d = delivery
    spec = d.app.projects.get("demo").spec
    spec.config["review"] = {"pre_land": {"mode": "gated", "executor": "remote_pull", "timeout_seconds": 5}}
    d.app.projects.update_config(spec)
    _, _, oid = d.waiting()
    assert d.app.ops.get("demo", oid).payload["pre_land_gated"]
    assert d.counts() == (0, 0, 0)


def test_first_claim_during_real_ci_cannot_cross_the_final_delivery_check(delivery, tmp_path):
    d = delivery
    marker, release = tmp_path / "running", tmp_path / "release"
    spec = d.app.projects.get("demo").spec
    script = """import pathlib, sys, time
ready, release = map(pathlib.Path, sys.argv[1:])
ready.touch()
deadline = time.monotonic() + 15
while not release.exists() and time.monotonic() < deadline:
    time.sleep(.02)
assert release.exists()
"""
    spec.config["verify"]["commands"][0]["cmd"] = ["python3", "-c", script, str(marker), str(release)]
    d.app.projects.update_config(spec)
    author = d.claim("A", "src/right.py")
    oid = d.submit(author, d.commit("validate", {SHARED: UPDATED}))
    with ThreadPoolExecutor(max_workers=1) as pool:
        attempt = pool.submit(d.run, oid)
        try:
            deadline = time.monotonic() + 15
            while not marker.exists() and not attempt.done() and time.monotonic() < deadline:
                time.sleep(.02)
            assert marker.exists(), d.app.ops.get("demo", oid).error
            holder = d.claim("B", SHARED)
        finally:
            release.touch()
        blocked = attempt.result(timeout=20)
    assert blocked.state == "queued" and blocked.result["path_conflict"]["holder_task_id"] == "B", blocked.error
    assert d.tip() == d.base and d.counts()[2] == 0
    assert d.app.tasks.get("demo", "B").claim_token == holder.claim_token
    assert not d.app.tasks.get("demo", "A").context.get("delivery_fence")
    d.release(holder, SHARED)
    final = d.run(oid)
    assert final.state == "succeeded" and d.counts()[2] == 1, final.error
    assert _git(d.bare, "show", "main:" + SHARED) == UPDATED.strip()


def _prepare_benchmark(d):
    checks = [("fast", 60), ("integration", 20)]
    files = {f"{name}/{i}.txt": str(i) for name, n in checks for i in range(n)}
    d.base = _push_branch_commit(d.work, d.base, "main", files, "inputs")
    spec = d.app.projects.get("demo").spec
    commands = []
    for stage, (name, n) in enumerate(checks):
        inputs = [f"{name}/{i}.txt" for i in range(n)]
        code = (
            "from pathlib import Path; from left import left; from right import right; "
            f"assert all(Path(f'{name}/{{i}}.txt').read_text() == str(i) for i in range({n})); "
            "assert min(left, right) >= 0 and not Path('src/bad.py').exists()"
        )
        commands.append(
            {
                "name": name,
                "stage": stage,
                "cmd": [sys.executable, "-c", code],
                "input_paths": [
                    *inputs,
                    "src/left.py",
                    "src/right.py",
                    "src/bad.py",
                    "pyproject.toml",
                ],
            }
        )
    commands.append(
        {
            "name": "stable",
            "stage": 1,
            "input_paths": ["init.txt"],
            "cmd": [sys.executable, "-c", "assert open('init.txt').read().strip() == 'v0'"],
        }
    )
    spec.config["verify"].update(commands=commands, fail_fast=True)
    d.app.projects.update_config(spec)
    seed = d.app.verifier.run_for_project(
        spec, d.app.plugins.get(spec.adapter), aggregate_key="seed", commit_sha=d.base
    )
    assert seed.status == "passed", seed.error
    changes = {
        "A": {"src/left.py": "left = 1"},
        "B": {"src/right.py": "right = 1"},
        "C": {"src/bad.py": "invalid = True"},
        "D": {"note.txt": "docs"},
    }
    candidates = [(d.claim(t), d.commit(t, change)) for t, change in changes.items()]
    _push_branch_commit(d.work, d.base, "main", {"other.txt": "advance"}, "advance")
    return [
        d.submit(task, head, **({"skip_ci_reason": "docs"} if task.task_id == "D" else {}))
        for task, head in candidates
    ]


def _benchmark_parallel_land(d):
    """Opt-in replay. Run with PYTHONPATH=src python3 tests/test_parallel_land_lifecycle.py [rounds].

    Use the same driver with each revision's src on PYTHONPATH. No timed assertions.
    Two workers start from a moved base. Rendezvous after candidate CI
    so both are ready to finalize. A failing candidate and an authorized skip
    wait for the second wave. All times are seconds since operation submission
    or durations. Each run records feedback when verification returns. Step
    times exclude cached work and may overlap. Finish is relative to the first
    submission in a round, for measuring throughput across concurrent operations.
    """
    ids = _prepare_benchmark(d)
    origin = d.app.ops.get("demo", ids[0]).created_at
    verifier = d.app.verifier
    execute, hashes = verifier.execute_spec, verifier._lane_tree_shas
    barrier = threading.Barrier(2, timeout=30)
    local = threading.local()

    def measure_hashes(*args):
        start = time.perf_counter()
        result = hashes(*args)
        local.hash_s = time.perf_counter() - start
        return result

    def measure_run(spec, plan, **kwargs):
        local.hash_s = 0
        start = time.perf_counter()
        result = execute(spec, plan, **kwargs)
        elapsed = time.perf_counter() - start
        steps = result.steps
        kind = "candidate"
        if kwargs.get("integration_tree_sha"):
            kind = "integration" if len(local.runs) == 1 else "recheck"
        local.runs.append(
            dict(
                kind=kind,
                status=result.status,
                feedback=time.time() - local.created,
                verify=elapsed,
                hashes=local.hash_s,
                checkout=result.workspace_prep_seconds,
                steps={s.name: s.duration_seconds for s in steps if not s.cached},
                hits=[s.name for s in steps if s.cached],
                skipped=len(plan.commands) - len(steps),
            )
        )
        if kind == "candidate" and result.status == "passed":
            before = time.perf_counter()
            barrier.wait()
            local.runs[-1]["barrier"] = time.perf_counter() - before
        return result

    def run(oid):
        local.created = d.app.ops.get("demo", oid).created_at
        local.runs = []
        op = d.run(oid)
        with d.app.db.read() as conn:
            started = conn.execute(
                "SELECT started_at FROM execution_attempts WHERE operation_id=?", (oid,)
            ).fetchone()[0]
        proof = op.result.get("merge_preview", {})
        if local.runs and op.state == "succeeded":
            merged = op.result["merge"]["new_head_sha"]
            assert proof["tree_oid"] == _git(d.bare, "rev-parse", merged + "^{tree}")
        return dict(
            state=op.state,
            basis=proof.get("basis"),
            queue=started - op.created_at,
            total=op.updated_at - op.created_at,
            finish=op.updated_at - origin,
            runs=local.runs,
        )

    verifier.execute_spec, verifier._lane_tree_shas = measure_run, measure_hashes
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = list(workers.map(run, ids[:2]))
        second = list(workers.map(run, ids[2:]))
    assert all(row["state"] == "succeeded" for row in first), first
    bases = {row["basis"] for row in first}
    assert bases == {"disjoint_merge", "integration_tree"}, first
    disjoint_row = next(row for row in first if row["basis"] == "disjoint_merge")
    recheck_row = next(row for row in first if row["basis"] == "integration_tree")
    assert [r["kind"] for r in disjoint_row["runs"]] == ["candidate"], disjoint_row
    assert [r["kind"] for r in recheck_row["runs"]] == ["candidate", "integration"], recheck_row
    assert second[0]["state"] == "failed" and [r["status"] for r in second[0]["runs"]] == [
        "failed"
    ], second
    assert second[1]["state"] == "succeeded" and second[1]["basis"] == "authorized_skip_ci", second
    assert not second[1]["runs"], second
    return first + second


if __name__ == "__main__":
    for _ in range(int(sys.argv[1]) if len(sys.argv) > 1 else 1):
        with tempfile.TemporaryDirectory() as tmp:
            delivery = Delivery(Path(tmp))
            try:
                print(json.dumps(_benchmark_parallel_land(delivery)), flush=True)
            finally:
                delivery.app.workspaces.close()
                delivery.app.db.close()
