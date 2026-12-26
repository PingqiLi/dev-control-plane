"""Finalization order, integration evidence and host admission under concurrent delivery."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from threading import Event
from types import SimpleNamespace

import pytest

from dcp.core import TaskSpec
from dcp.pipeline.merge import projected_pr_tree
from dcp.server.services import merge_preview
from test_land_fencing import _git, _init_bare_and_work, _push_branch_commit
from test_parallel_land_lifecycle import Delivery, _benchmark_parallel_land
from test_parallel_merge_preview import _run_summary, candidate, execute
from test_python_monorepo_delivery import _project


def test_parallel_candidates_finalize_once_each(tmp_path):
    delivery = Delivery(tmp_path)
    try:
        first, second, *_ = _benchmark_parallel_land(delivery)
        # The first integration sees only an unrelated base change (other.txt) and reuses
        # candidate verification directly via disjoint_merge without a redundant integration run.
        # The next includes a change to both lanes' inputs, re-verifying while stable hits lane_cache.
        by_basis = {row["basis"]: row for row in (first, second)}
        assert set(by_basis) == {"disjoint_merge", "integration_tree"}
        assert len(by_basis["disjoint_merge"]["runs"]) == 1
        assert set(by_basis["integration_tree"]["runs"][1]["hits"]) == {"stable"}
    finally:
        delivery.app.workspaces.close()
        delivery.app.db.close()


class _QueuedCancellation(Event):
    """Signal the first poll so workers can be queued in a known order."""

    def __init__(self):
        super().__init__()
        self.polled = Event()

    def is_set(self):
        self.polled.set()
        return super().is_set()


@pytest.mark.parametrize("merge_raises", [False, True])
def test_fifo_cancellation_and_independent_targets(monkeypatch, merge_raises):
    spec = object()
    app = SimpleNamespace(projects={"p": SimpleNamespace(spec=spec), "q": SimpleNamespace(spec=spec)})
    ci = SimpleNamespace(github_pr=False, use_skip_ci=False)
    held, release = Event(), Event()
    bases = {("p", "main"): 0, ("p", "next"): 0, ("q", "main"): 0}
    checks = []

    def preview(app, spec, op, pr, observations, **kwargs):
        key = op.project_id, op.payload["target_branch"]
        observations["merge_preview"] = {"base_sha": bases[key]}
        checks.append((op.payload["task_id"], bases[key]))

    def base(app, spec, payload, pr, repo, branch):
        return bases[payload["project"], branch]

    monkeypatch.setattr(merge_preview, "preview", preview)
    monkeypatch.setattr(merge_preview, "_check_result", lambda *args: None)
    monkeypatch.setattr(merge_preview, "_base", base)

    def run(task, cancel, project="p", branch="main"):
        op = SimpleNamespace(project_id=project, payload=dict(task_id=task, project=project, target_branch=branch))
        with merge_preview.checked_window(
            app, spec, None, op, cancel, {}, lambda *args: nullcontext(), branch, None, "merge", ci,
        ) as stop:
            if stop:
                return stop
            if task == "holder":
                held.set()
                assert release.wait(10)
                if merge_raises:
                    raise RuntimeError("merge failed")
            bases[project, branch] += 1

    with ThreadPoolExecutor(max_workers=6) as pool:
        holder = pool.submit(run, "holder", Event())
        try:
            assert held.wait(3)
            queued, cancellations = {}, {}
            for name in ("first", "cancel", "last"):
                cancellations[name] = _QueuedCancellation()
                queued[name] = pool.submit(run, name, cancellations[name])
                assert cancellations[name].polled.wait(2)
            cancellations["cancel"].set()
            assert queued["cancel"].result(timeout=1) == (
                "cancelled", {"delivered": False}, "cancelled_by_request",
            )
            assert pool.submit(run, "branch", Event(), "p", "next").result(timeout=2) is None
            assert pool.submit(run, "project", Event(), "q").result(timeout=2) is None
            assert checks == [("holder", 0), ("branch", 0), ("project", 0)]
        finally:
            release.set()
        if merge_raises:
            with pytest.raises(RuntimeError, match="merge failed"):
                holder.result()
        else:
            assert holder.result() is None
        assert queued["first"].result(timeout=2) is None
        assert queued["last"].result(timeout=2) is None
    initial = 0 if merge_raises else 1
    assert checks[-2:] == [("first", initial), ("last", initial + 1)]
    assert ("p", "main") not in merge_preview._finalizers


@pytest.mark.parametrize("initializer_changed", [False, True])
def test_integration_cache_covers_python_package_initializer(tmp_path, initializer_changed):
    bare, work, base = _init_bare_and_work(tmp_path)
    path, initializer = "tests/unit/test_value.py", "tests/unit/__init__.py"
    base = _push_branch_commit(work, base, "main", {
        "tests/__init__.py": "", initializer: "VALUE = 1\n",
    }, "package")
    head = _push_branch_commit(work, base, "topic", {
        path: "from . import VALUE\ndef test_value(): assert VALUE == 1\n",
    }, "add test")
    change = {initializer: "VALUE = 2\n"} if initializer_changed else {"docs.md": "new"}
    live = _push_branch_commit(work, base, "main", change, "advance")
    app, _, _ = _project(tmp_path, bare)
    app.tasks.add_task("demo", TaskSpec("T", "Test change", owned_paths=(path,)))
    claim = app.tasks.claim_task("demo", "T", owner_thread="dev", harness="codex")
    op = execute(app, claim, head)
    proof = op.result["merge_preview"]
    assert proof["base_sha"] == live
    if initializer_changed:
        assert proof["basis"] == "integration_tree"
        step, = _run_summary(app, proof["run_id"])["steps"]
        assert op.state == "failed" and op.result["error_code"] == "integration_check_failed"
        assert not step["cached"] and "assert 2 == 1" in step["tail_excerpt"]
        assert _git(bare, "rev-parse", "main") == live
    else:
        assert op.state == "succeeded" and proof["basis"] == "disjoint_merge"
        assert proof["reused_from_run_id"] == op.result["decision"]["verification"]["run_id"]


@pytest.mark.parametrize("options", [{"allow_reuse": False}, {"mode": "full"}, {}])
def test_forced_or_untracked_integration_runs_fresh(tmp_path, monkeypatch, options):
    marker = tmp_path / "failed"
    app, bare, _, _, head, live = candidate(
        tmp_path, check=f"from pathlib import Path; assert not Path({str(marker)!r}).exists()",
    )
    spec = app.projects.get("demo").spec
    if options:
        spec.config["verify"]["commands"][0]["input_paths"] = ["init.txt"]
    plugin = app.plugins.get(spec.adapter)
    op = SimpleNamespace(payload={"commit_sha": head, **options}, aggregate_key="task:T", operation_id="land")
    proof = dict(base_sha=live, commit_sha=head, strategy="squash",
                 tree_oid=projected_pr_tree(bare, live, head, "squash"),
                 candidate_tree_oid=_git(bare, "rev-parse", head + "^{tree}"))
    # Repeated checks of the same tree in one second must not bypass a fresh run.
    for key in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
        monkeypatch.setenv(key, "2025-01-01T00:00:00Z")
    seed = SimpleNamespace(payload={"commit_sha": head}, aggregate_key="task:T", operation_id="seed")
    assert merge_preview._check_result(app, spec, plugin, seed, Event(), proof, False) is None
    with app.db.read() as conn:
        assert bool(conn.execute("SELECT 1 FROM lane_cache").fetchone()) == bool(options)
    marker.touch()
    state, detail, _ = merge_preview._check_result(app, spec, plugin, op, Event(), proof, False)
    assert state == "failed" and detail["error_code"] == "integration_check_failed"
    assert not detail["verification"]["steps"][0]["cached"]
    # A forced failure also retires the earlier passing lane for subsequent integrations.
    assert merge_preview._check_result(app, spec, plugin, seed, Event(), proof, False)[0] == "failed"


def test_integration_priority_reaches_local_gate(tmp_path):
    priorities = []

    class Gate:
        def acquire_blocking(self, lease_id, *, priority=0, **kwargs):
            priorities.append(priority)
            return SimpleNamespace(lease_id=lease_id), 0

        def release(self, lease_id, *, cleanup_verified):
            assert cleanup_verified

    app, _, _, claim, head, _ = candidate(tmp_path)
    app.verifier.capacity_gate = Gate()
    op = execute(app, claim, head)
    assert op.state == "succeeded", op.error
    assert priorities == [0, 10]


@pytest.mark.parametrize("legacy", [True, False])
def test_docker_admission_with_both_gate_signatures(tmp_path, legacy):
    seen = []

    class Legacy:
        def acquire_blocking(self, lease_id, *, owner, cpu_cores, memory_mb, lease_seconds, cancel_event):
            seen.append(None)
            return None, 0

    class Gate:
        def acquire_blocking(self, lease_id, *, priority=0, **kwargs):
            seen.append(priority)
            return None, 0

    app, _, _, _, head, _ = candidate(tmp_path)
    spec = app.projects.get("demo").spec
    spec.config["verify"]["executor"] = "docker_host"
    app.verifier.capacity_gate = Legacy() if legacy else Gate()
    plan = app.verifier.build_run_spec(
        spec, app.plugins.get(spec.adapter), aggregate_key="task:T", commit_sha=head, changed_files=("app.py",),
    )
    result = app.verifier.execute_spec(spec, plan, capacity_priority=10)
    assert seen == [None if legacy else 10], result.error
    assert result.steps[0].cancelled  # Gate declined before launching a container.
