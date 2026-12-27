"""Tests for PIPE-357 dual-channel finalizer (`_finalizer_turn` + `_recheck_turn`) and `disjoint_reason` telemetry."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from dcp.core import TaskSpec
from dcp.server import WorkerPool
from dcp.server.lifecycle import ShutdownController
from dcp.server.services import merge_preview
from test_land_fencing import _git, _init_bare_and_work, _push_branch_commit
from test_parallel_merge_preview import _all_runs, execute
from test_path_scope_option_c import _land, _setup_app
from test_pipe_352_optimizations import _disjoint_app


class _QueuedCancellation(threading.Event):
    """Signal once a waiter begins polling so FIFO queue ordering is deterministic."""

    def __init__(self) -> None:
        super().__init__()
        self.polled = threading.Event()

    def is_set(self) -> bool:
        self.polled.set()
        return super().is_set()


def test_same_target_heavy_rechecks_serialize_without_race_or_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = object()
    app = SimpleNamespace(projects={"p": SimpleNamespace(spec=spec)})
    state_lock = threading.Lock()
    state = {"base": 0, "active": 0, "max_active": 0}
    first_in_recheck = threading.Event()
    release_first = threading.Event()
    timeline: list[tuple[str, str, str]] = []
    recheck_calls: list[tuple[str, str]] = []

    def fake_preview(app, spec, op, pr, observations, **kwargs):
        with state_lock:
            base = f"base-{state['base']}"
        prev = observations.get("merge_preview", {})
        if prev.get("base_sha") == base and prev.get("strategy") == kwargs.get("strategy"):
            return None
        observations["merge_preview"] = {
            "base_sha": base,
            "commit_sha": op.payload["commit_sha"],
            "strategy": kwargs.get("strategy"),
            "tree_oid": f"tree-{op.payload['task_id']}-{base}",
            "candidate_tree_oid": f"cand-{op.payload['task_id']}",
        }
        return None

    def fake_fast_proof(app, spec, plugin, op, proof, skip_ci):
        return False

    def fake_recheck(app, spec, plugin, op, cancel, proof):
        tid = op.payload["task_id"]
        with state_lock:
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
            timeline.append(("recheck_start", tid, proof["base_sha"]))
            recheck_calls.append((tid, proof["base_sha"]))
        try:
            if not first_in_recheck.is_set():
                first_in_recheck.set()
                assert release_first.wait(timeout=5.0)
            proof["basis"] = "integration_tree"
            with state_lock:
                timeline.append(("recheck_end", tid, proof["base_sha"]))
            return None
        finally:
            with state_lock:
                state["active"] -= 1

    def fake_base(app, spec, payload, pr, repo, branch):
        with state_lock:
            return f"base-{state['base']}"

    monkeypatch.setattr(merge_preview, "preview", fake_preview)
    monkeypatch.setattr(merge_preview, "_try_fast_proof", fake_fast_proof)
    monkeypatch.setattr(merge_preview, "_run_integration_check", fake_recheck)
    monkeypatch.setattr(merge_preview, "_base", fake_base)

    def run_worker(task_id: str):
        op = SimpleNamespace(
            project_id="p",
            payload={"task_id": task_id, "commit_sha": f"head-{task_id}", "target_branch": "main"},
        )
        ci = SimpleNamespace(github_pr=False, use_skip_ci=False)
        observations: dict = {}
        with merge_preview.checked_window(
            app, spec, None, op, threading.Event(), observations, lambda *a: nullcontext(), "main", None, "squash", ci
        ) as stop:
            assert stop is None, stop
            with state_lock:
                state["base"] += 1
                new_base = f"base-{state['base']}"
                timeline.append(("merged", task_id, new_base))
        return task_id, observations["merge_preview"]["base_sha"]

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(run_worker, f"slow-{i}") for i in (1, 2, 3)]
        try:
            assert first_in_recheck.wait(timeout=3.0)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                with merge_preview._rechecks_lock:
                    queued = len(merge_preview._rechecks.get(("p", "main"), ()))
                if queued == 3:
                    break
                time.sleep(0.01)
            assert queued == 3
        finally:
            release_first.set()
        results = [f.result(timeout=5.0) for f in futures]

    assert state["max_active"] == 1
    assert len(recheck_calls) == 3
    assert [base for _, base in recheck_calls] == ["base-0", "base-1", "base-2"]
    assert {base for _, base in results} == {"base-0", "base-1", "base-2"}
    # Strictly serialized: each worker completes merge before the next starts recheck on the new base.
    for idx in range(3):
        start_ev, end_ev, merge_ev = timeline[idx * 3 : (idx + 1) * 3]
        assert start_ev[0] == "recheck_start"
        assert end_ev[0] == "recheck_end"
        assert merge_ev[0] == "merged"
        assert start_ev[1] == end_ev[1] == merge_ev[1]
        assert start_ev[2] == end_ev[2] == f"base-{idx}"
        assert merge_ev[2] == f"base-{idx + 1}"
    assert ("p", "main") not in merge_preview._finalizers
    assert ("p", "main") not in merge_preview._rechecks


def test_recheck_refresh_promotes_to_fast_proof_without_rerunning_integration_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = object()
    app = SimpleNamespace(projects={"p": SimpleNamespace(spec=spec)})
    state = {"base": 0}
    holder_in_recheck = threading.Event()
    release_holder = threading.Event()
    recheck_tasks: list[str] = []

    def fake_preview(app, spec, op, pr, observations, **kwargs):
        base = f"base-{state['base']}"
        prev = observations.get("merge_preview", {})
        if prev.get("base_sha") == base and prev.get("strategy") == kwargs.get("strategy"):
            return None
        observations["merge_preview"] = {
            "base_sha": base,
            "commit_sha": op.payload["commit_sha"],
            "strategy": kwargs.get("strategy"),
            "tree_oid": f"tree-{op.payload['task_id']}-{base}",
            "candidate_tree_oid": f"cand-{op.payload['task_id']}",
        }
        return None

    def fake_fast_proof(app, spec, plugin, op, proof, skip_ci):
        # On base-1, the waiting worker's refreshed preview now qualifies for fast proof!
        if op.payload["task_id"] == "waiter" and proof["base_sha"] == "base-1":
            proof["basis"] = "disjoint_merge"
            proof["disjoint_reason"] = "disjoint_ok"
            return True
        return False

    def fake_recheck(app, spec, plugin, op, cancel, proof):
        recheck_tasks.append(op.payload["task_id"])
        if op.payload["task_id"] == "holder":
            holder_in_recheck.set()
            assert release_holder.wait(timeout=5.0)
        proof["basis"] = "integration_tree"
        return None

    def fake_base(app, spec, payload, pr, repo, branch):
        return f"base-{state['base']}"

    monkeypatch.setattr(merge_preview, "preview", fake_preview)
    monkeypatch.setattr(merge_preview, "_try_fast_proof", fake_fast_proof)
    monkeypatch.setattr(merge_preview, "_run_integration_check", fake_recheck)
    monkeypatch.setattr(merge_preview, "_base", fake_base)

    def run_worker(task_id: str):
        op = SimpleNamespace(
            project_id="p",
            payload={"task_id": task_id, "commit_sha": f"head-{task_id}", "target_branch": "main"},
        )
        ci = SimpleNamespace(github_pr=False, use_skip_ci=False)
        observations: dict = {}
        with merge_preview.checked_window(
            app, spec, None, op, threading.Event(), observations, lambda *a: nullcontext(), "main", None, "squash", ci
        ) as stop:
            assert stop is None, stop
            state["base"] += 1
        return observations["merge_preview"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_holder = pool.submit(run_worker, "holder")
        try:
            assert holder_in_recheck.wait(timeout=3.0)
            f_waiter = pool.submit(run_worker, "waiter")
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                with merge_preview._rechecks_lock:
                    if len(merge_preview._rechecks.get(("p", "main"), ())) == 2:
                        break
                time.sleep(0.01)
        finally:
            release_holder.set()
        holder_proof = f_holder.result(timeout=5.0)
        waiter_proof = f_waiter.result(timeout=5.0)

    assert holder_proof["basis"] == "integration_tree"
    assert waiter_proof["basis"] == "disjoint_merge"
    assert waiter_proof["base_sha"] == "base-1"
    assert recheck_tasks == ["holder"]
    assert ("p", "main") not in merge_preview._finalizers
    assert ("p", "main") not in merge_preview._rechecks


@pytest.mark.parametrize("fast_kind", ["disjoint_merge", "authorized_skip_ci"])
def test_fast_path_lands_bypass_slow_recheck_on_same_target(
    monkeypatch: pytest.MonkeyPatch,
    fast_kind: str,
) -> None:
    spec = object()
    app = SimpleNamespace(projects={"p": SimpleNamespace(spec=spec)})
    state = {"base": 0}
    slow_in_recheck = threading.Event()
    fast_merged = threading.Event()
    recheck_calls: list[tuple[str, str]] = []
    merge_order: list[str] = []

    def fake_preview(app, spec, op, pr, observations, **kwargs):
        base = f"base-{state['base']}"
        prev = observations.get("merge_preview", {})
        if prev.get("base_sha") == base and prev.get("strategy") == kwargs.get("strategy"):
            return None
        observations["merge_preview"] = {
            "base_sha": base,
            "commit_sha": op.payload["commit_sha"],
            "strategy": kwargs.get("strategy"),
            "tree_oid": f"tree-{op.payload['task_id']}-{base}",
            "candidate_tree_oid": f"cand-{op.payload['task_id']}",
        }
        return None

    def fake_fast_proof(app, spec, plugin, op, proof, skip_ci):
        if skip_ci:
            proof["basis"] = "authorized_skip_ci"
            return True
        if op.payload["task_id"] == "fast-worker" and fast_kind == "disjoint_merge":
            proof["basis"] = "disjoint_merge"
            proof["disjoint_reason"] = "disjoint_ok"
            return True
        return False

    def fake_recheck(app, spec, plugin, op, cancel, proof):
        tid = op.payload["task_id"]
        recheck_calls.append((tid, proof["base_sha"]))
        if len(recheck_calls) == 1:
            slow_in_recheck.set()
            assert fast_merged.wait(timeout=5.0), "fast-path worker was blocked behind slow recheck!"
        proof["basis"] = "integration_tree"
        return None

    def fake_base(app, spec, payload, pr, repo, branch):
        return f"base-{state['base']}"

    monkeypatch.setattr(merge_preview, "preview", fake_preview)
    monkeypatch.setattr(merge_preview, "_try_fast_proof", fake_fast_proof)
    monkeypatch.setattr(merge_preview, "_run_integration_check", fake_recheck)
    monkeypatch.setattr(merge_preview, "_base", fake_base)

    def run_worker(task_id: str, *, skip_ci: bool = False):
        op = SimpleNamespace(
            project_id="p",
            payload={"task_id": task_id, "commit_sha": f"head-{task_id}", "target_branch": "main"},
        )
        ci = SimpleNamespace(github_pr=False, use_skip_ci=skip_ci)
        observations: dict = {}
        with merge_preview.checked_window(
            app, spec, None, op, threading.Event(), observations, lambda *a: nullcontext(), "main", None, "squash", ci
        ) as stop:
            assert stop is None, stop
            state["base"] += 1
            merge_order.append(task_id)
            if task_id == "fast-worker":
                fast_merged.set()
        return observations["merge_preview"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_slow = pool.submit(run_worker, "slow-worker")
        assert slow_in_recheck.wait(timeout=3.0)
        f_fast = pool.submit(run_worker, "fast-worker", skip_ci=(fast_kind == "authorized_skip_ci"))
        fast_proof = f_fast.result(timeout=3.0)
        slow_proof = f_slow.result(timeout=5.0)

    assert merge_order == ["fast-worker", "slow-worker"]
    assert fast_proof["basis"] == fast_kind
    assert slow_proof["basis"] == "integration_tree"
    assert recheck_calls == [("slow-worker", "base-0"), ("slow-worker", "base-1")]
    assert ("p", "main") not in merge_preview._finalizers
    assert ("p", "main") not in merge_preview._rechecks


@pytest.mark.parametrize("merge_raises", [False, True])
def test_cancel_queued_waiter_in_recheck_turn_unblocks_subsequent_waiters(
    monkeypatch: pytest.MonkeyPatch,
    merge_raises: bool,
) -> None:
    spec = object()
    app = SimpleNamespace(projects={"p": SimpleNamespace(spec=spec)})
    state = {"base": 0}
    held = threading.Event()
    release = threading.Event()
    recheck_calls: list[tuple[str, str]] = []

    def fake_preview(app, spec, op, pr, observations, **kwargs):
        base = f"base-{state['base']}"
        prev = observations.get("merge_preview", {})
        if prev.get("base_sha") == base and prev.get("strategy") == kwargs.get("strategy"):
            return None
        observations["merge_preview"] = {
            "base_sha": base,
            "commit_sha": op.payload["commit_sha"],
            "strategy": kwargs.get("strategy"),
            "tree_oid": f"tree-{op.payload['task_id']}-{base}",
            "candidate_tree_oid": f"cand-{op.payload['task_id']}",
        }
        return None

    def fake_fast_proof(app, spec, plugin, op, proof, skip_ci):
        return False

    def fake_recheck(app, spec, plugin, op, cancel, proof):
        tid = op.payload["task_id"]
        recheck_calls.append((tid, proof["base_sha"]))
        if tid == "holder":
            held.set()
            assert release.wait(timeout=10.0)
        proof["basis"] = "integration_tree"
        return None

    def fake_base(app, spec, payload, pr, repo, branch):
        return f"base-{state['base']}"

    monkeypatch.setattr(merge_preview, "preview", fake_preview)
    monkeypatch.setattr(merge_preview, "_try_fast_proof", fake_fast_proof)
    monkeypatch.setattr(merge_preview, "_run_integration_check", fake_recheck)
    monkeypatch.setattr(merge_preview, "_base", fake_base)

    def run_worker(task_id: str, cancel: threading.Event):
        op = SimpleNamespace(
            project_id="p",
            payload={"task_id": task_id, "commit_sha": f"head-{task_id}", "target_branch": "main"},
        )
        ci = SimpleNamespace(github_pr=False, use_skip_ci=False)
        with merge_preview.checked_window(
            app, spec, None, op, cancel, {}, lambda *a: nullcontext(), "main", None, "squash", ci
        ) as stop:
            if stop is not None:
                return stop
            if task_id == "holder" and merge_raises:
                raise RuntimeError("merge failed")
            state["base"] += 1
        return None

    with ThreadPoolExecutor(max_workers=5) as pool:
        holder = pool.submit(run_worker, "holder", threading.Event())
        try:
            assert held.wait(timeout=3.0)
            queued: dict[str, object] = {}
            cancellations: dict[str, _QueuedCancellation] = {}
            for expected_len, name in enumerate(("first", "cancel", "last"), start=2):
                cancellations[name] = _QueuedCancellation()
                queued[name] = pool.submit(run_worker, name, cancellations[name])
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    with merge_preview._rechecks_lock:
                        if len(merge_preview._rechecks.get(("p", "main"), ())) == expected_len:
                            break
                    time.sleep(0.01)
                assert cancellations[name].polled.wait(timeout=2.0)

            cancellations["cancel"].set()
            assert queued["cancel"].result(timeout=2.0) == (
                "cancelled",
                {"delivered": False},
                "cancelled_by_request",
            )
            with merge_preview._rechecks_lock:
                assert len(merge_preview._rechecks.get(("p", "main"), ())) == 3
        finally:
            release.set()

        if merge_raises:
            with pytest.raises(RuntimeError, match="merge failed"):
                holder.result(timeout=5.0)
        else:
            assert holder.result(timeout=5.0) is None
        assert queued["first"].result(timeout=5.0) is None
        assert queued["last"].result(timeout=5.0) is None

    initial = 0 if merge_raises else 1
    assert recheck_calls == [
        ("holder", "base-0"),
        ("first", f"base-{initial}"),
        ("last", f"base-{initial + 1}"),
    ]
    assert ("p", "main") not in merge_preview._finalizers
    assert ("p", "main") not in merge_preview._rechecks


def test_disjoint_reason_telemetry_records_exact_reasons(tmp_path: Path) -> None:
    def _run_case(subdir: str, main_change: dict[str, str], commands: list[dict], **land_kw):
        app, _, _, claim, head, _ = _disjoint_app(
            tmp_path / subdir,
            main_change=main_change,
            commands=commands,
        )
        try:
            return execute(app, claim, head, **land_kw)
        finally:
            app.workspaces.close()
            app.db.close()

    # 1. Success -> disjoint_ok
    op = _run_case(
        "ok",
        main_change={"docs/readme.md": "updated\n"},
        commands=[
            {"name": "lane-a", "cmd": [sys.executable, "-c", "print('ok')"], "input_paths": ["src/a"]},
        ],
    )
    assert op.state == "succeeded", op.error
    assert op.result["merge_preview"]["basis"] == "disjoint_merge"
    assert op.result["merge_preview"]["disjoint_reason"] == "disjoint_ok"

    # 2. Empty inputs require a recheck only for the untracked lane.
    op2 = _run_case(
        "empty",
        main_change={"docs/readme.md": "updated\n"},
        commands=[
            {"name": "tracked", "cmd": [sys.executable, "-c", "print('ok')"], "input_paths": ["src/a"]},
            {"name": "untracked", "cmd": [sys.executable, "-c", "print('ok')"]},
        ],
    )
    assert op2.state == "succeeded", op2.error
    assert op2.result["merge_preview"]["basis"] == "integration_tree"
    assert op2.result["merge_preview"]["disjoint_reason"] == "partial_disjoint:overlap=untracked"

    # 3. Wildcard input -> wildcard_input:<lane>
    op3 = _run_case(
        "wildcard",
        main_change={"docs/readme.md": "updated\n"},
        commands=[
            {"name": "broad", "cmd": [sys.executable, "-c", "print('ok')"], "input_paths": ["."]},
        ],
    )
    assert op3.state == "succeeded", op3.error
    assert op3.result["merge_preview"]["basis"] == "integration_tree"
    assert op3.result["merge_preview"]["disjoint_reason"] == "wildcard_input:broad"

    # 4. Global trigger -> global_trigger:<path>
    op4 = _run_case(
        "trigger",
        main_change={"pyproject.toml": "[project]\nname = 'demo'\nversion = '0.2.0'\n"},
        commands=[
            {"name": "lane-a", "cmd": [sys.executable, "-c", "print('ok')"], "input_paths": ["src/a"]},
        ],
    )
    assert op4.state == "succeeded", op4.error
    assert op4.result["merge_preview"]["basis"] == "integration_tree"
    assert op4.result["merge_preview"]["disjoint_reason"] == "global_trigger:pyproject.toml"

    # 5. Specific lane overlap leaves the other lane reusable.
    op5 = _run_case(
        "overlap",
        main_change={"src/b/other.py": "OTHER = 2\n"},
        commands=[
            {"name": "lane-a", "cmd": [sys.executable, "-c", "print('ok')"], "input_paths": ["src/a"]},
            {"name": "lane-b", "cmd": [sys.executable, "-c", "print('ok')"], "input_paths": ["src/b/other.py"]},
        ],
    )
    assert op5.state == "succeeded", op5.error
    assert op5.result["merge_preview"]["basis"] == "integration_tree"
    assert op5.result["merge_preview"]["disjoint_reason"] == "partial_disjoint:overlap=lane-b"

    # 6. Direct fail-closed reasons must never mutate `basis`
    dummy_spec = SimpleNamespace(project_id="demo", config={"verify": {"repo_path": str(tmp_path)}})
    dummy_app = SimpleNamespace(
        verifier=SimpleNamespace(
            build_run_spec=lambda *a, **kw: SimpleNamespace(
                executor="local_sandbox",
                commit_sha="b" * 40,
                commands=(SimpleNamespace(name="unit", input_paths=("src/a",)),),
                plan_digest="digest-1",
            ),
            find_passing=lambda *a, **kw: None,
        )
    )
    base_proof = {
        "base_sha": "c" * 40,
        "commit_sha": "b" * 40,
        "tree_oid": "d" * 40,
        "candidate_tree_oid": "e" * 40,
        "strategy": "squash",
    }
    cases = [
        ({"mode": "full"}, base_proof, "full_mode"),
        ({"allow_reuse": False}, base_proof, "reuse_disabled"),
        ({}, {**base_proof, "strategy": "ff-only"}, "ff_only"),
        ({}, base_proof, "no_authoritative_base"),
        ({"authoritative_base_sha": "a" * 40}, base_proof, "candidate_not_passed"),
    ]
    for payload, template, expected_reason in cases:
        proof = dict(template)
        op_stub = SimpleNamespace(payload=payload, aggregate_key="task:T")
        assert merge_preview._try_disjoint_merge_reuse(dummy_app, dummy_spec, object(), op_stub, proof) is False
        assert proof["disjoint_reason"] == expected_reason
        assert "basis" not in proof


@pytest.mark.parametrize("path_kind", ["fast_path", "recheck_path"])
def test_enter_commit_phase_fence_on_fast_and_recheck_paths(
    monkeypatch: pytest.MonkeyPatch,
    path_kind: str,
) -> None:
    spec = object()
    ci = SimpleNamespace(github_pr=False, use_skip_ci=False)

    def fake_preview(app, spec, op, pr, observations, **kwargs):
        observations["merge_preview"] = {
            "base_sha": "base-0",
            "commit_sha": op.payload["commit_sha"],
            "strategy": kwargs.get("strategy"),
            "tree_oid": "tree-0",
            "candidate_tree_oid": "cand-0",
        }
        return None

    def fake_fast_proof(app, spec, plugin, op, proof, skip_ci):
        if path_kind == "fast_path":
            proof["basis"] = "disjoint_merge"
            return True
        return False

    monkeypatch.setattr(merge_preview, "preview", fake_preview)
    monkeypatch.setattr(merge_preview, "_try_fast_proof", fake_fast_proof)
    monkeypatch.setattr(merge_preview, "_base", lambda *a, **kw: "base-0")

    # 1. Maintenance requeue begins before `enter_commit_phase` -> refuses merge even if cancel is not set.
    lifecycle_requeue = ShutdownController()
    app_requeue = SimpleNamespace(projects={"p": SimpleNamespace(spec=spec)}, lifecycle=lifecycle_requeue)
    op_requeue = SimpleNamespace(
        project_id="p",
        claim_token="claim-requeue",
        payload={"task_id": "T1", "commit_sha": "head-1", "target_branch": "main"},
    )

    def recheck_triggers_maintenance(app, spec, plugin, op, cancel, proof):
        lifecycle_requeue.begin(requeue_pre_merge=True)
        proof["basis"] = "integration_tree"
        return None

    monkeypatch.setattr(merge_preview, "_run_integration_check", recheck_triggers_maintenance)
    if path_kind == "fast_path":
        lifecycle_requeue.begin(requeue_pre_merge=True)

    with merge_preview.checked_window(
        app_requeue, spec, None, op_requeue, threading.Event(), {}, lambda *a: nullcontext(), "main", None, "squash", ci
    ) as stop:
        assert stop == ("cancelled", {"delivered": False}, "requeued_for_maintenance")
    assert not lifecycle_requeue.in_commit_phase("claim-requeue")
    assert ("p", "main") not in merge_preview._finalizers
    assert ("p", "main") not in merge_preview._rechecks

    # 2. Normal path enters commit phase; late maintenance drains instead of cancelling.
    lifecycle_commit = ShutdownController()
    app_commit = SimpleNamespace(projects={"p": SimpleNamespace(spec=spec)}, lifecycle=lifecycle_commit)
    cancel_commit = threading.Event()
    op_commit = SimpleNamespace(
        project_id="p",
        claim_token="claim-commit",
        payload={"task_id": "T2", "commit_sha": "head-2", "target_branch": "main"},
    )
    monkeypatch.setattr(
        merge_preview,
        "_run_integration_check",
        lambda app, spec, plugin, op, cancel, proof: proof.update(basis="integration_tree") or None,
    )

    with lifecycle_commit.track_operation("claim-commit", cancel_commit, kind="deliver"):
        with merge_preview.checked_window(
            app_commit, spec, None, op_commit, cancel_commit, {}, lambda *a: nullcontext(), "main", None, "squash", ci
        ) as stop:
            assert stop is None
            assert lifecycle_commit.in_commit_phase("claim-commit")
            lifecycle_commit.begin(requeue_pre_merge=True)
            assert not cancel_commit.is_set()
            assert not lifecycle_commit.is_requeue_signalled("claim-commit")
    assert not lifecycle_commit.in_commit_phase("claim-commit")
    assert ("p", "main") not in merge_preview._finalizers
    assert ("p", "main") not in merge_preview._rechecks


def test_e2e_two_concurrent_heavy_rechecks_serialize_and_land_cleanly(tmp_path: Path) -> None:
    bare, work, base = _init_bare_and_work(tmp_path)
    base = _push_branch_commit(
        work,
        base,
        "main",
        {"src/left.py": "LEFT = 0\n", "src/right.py": "RIGHT = 0\n", "src/shared_note.txt": "v0\n"},
        "seed",
    )
    head_a = _push_branch_commit(work, base, "topic-a", {"src/left.py": "LEFT = 1\n"}, "edit left")
    head_b = _push_branch_commit(work, base, "topic-b", {"src/right.py": "RIGHT = 1\n"}, "edit right")
    # Move main on an overlapping input path so BOTH tasks require integration_tree recheck.
    _push_branch_commit(work, base, "main", {"src/shared_note.txt": "v1\n"}, "advance main")

    cfg = {
        "verify": {
            "executor": "local_sandbox",
            "repo_path": str(bare),
            "commands": [
                {
                    "name": "suite",
                    "cmd": [
                        sys.executable,
                        "-c",
                        "import pathlib; assert pathlib.Path('src/shared_note.txt').exists()",
                    ],
                    "input_paths": ["src"],
                }
            ],
        },
        "merge": {"strategy": "squash", "target_branch": "main", "local_only": True},
    }
    app = _setup_app(tmp_path, bare, extra_cfg=cfg)
    try:
        app.tasks.add_task("demo", TaskSpec("A", "Edit left", owned_paths=("src/left.py",)))
        app.tasks.add_task("demo", TaskSpec("B", "Edit right", owned_paths=("src/right.py",)))
        claim_a = app.tasks.claim_task("demo", "A", owner_thread="dev-a", harness="codex")
        claim_b = app.tasks.claim_task("demo", "B", owner_thread="dev-b", harness="codex")
        op_a_id = _land(app, claim_a, head_a).body["operation"]["operation_id"]
        op_b_id = _land(app, claim_b, head_b).body["operation"]["operation_id"]

        barrier = threading.Barrier(2, timeout=15.0)
        orig_execute = app.verifier.execute_spec
        integration_runs: list[str] = []
        run_lock = threading.Lock()

        def spy_execute(spec, plan, **kwargs):
            res = orig_execute(spec, plan, **kwargs)
            if kwargs.get("integration_tree_sha"):
                with run_lock:
                    integration_runs.append(str(kwargs.get("task_id")))
            elif res.status == "passed":
                barrier.wait()
            return res

        app.verifier.execute_spec = spy_execute

        def run_op(oid: str):
            assert WorkerPool(app).run_once(run_maintenance=False, project_id="demo", operation_id=oid)
            return app.ops.get("demo", oid)

        with ThreadPoolExecutor(max_workers=2) as pool:
            fa = pool.submit(run_op, op_a_id)
            fb = pool.submit(run_op, op_b_id)
            op_a = fa.result(timeout=30.0)
            op_b = fb.result(timeout=30.0)

        assert op_a.state == "succeeded", op_a.error
        assert op_b.state == "succeeded", op_b.error
        assert op_a.result["merge_preview"]["basis"] == "integration_tree"
        assert op_b.result["merge_preview"]["basis"] == "integration_tree"
        assert op_a.result["merge_preview"]["disjoint_reason"] == "overlap:suite"
        assert op_b.result["merge_preview"]["disjoint_reason"] == "overlap:suite"
        # Each task ran integration_tree verification ONCE — zero base_branch_moved retries!
        assert sorted(integration_runs) == ["A", "B"]
        assert "LEFT = 1" in _git(bare, "show", "main:src/left.py")
        assert "RIGHT = 1" in _git(bare, "show", "main:src/right.py")
        assert len(_all_runs(app)) == 4  # 2 candidate + 2 integration (no wasted retries)
    finally:
        app.workspaces.close()
        app.db.close()
