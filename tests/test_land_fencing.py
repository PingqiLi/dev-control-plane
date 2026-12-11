"""Regression tests for PIPE-14: pre-merge transactional delivery fencing & merged_pending_settlement recovery."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from dcp.core import ConflictError, ProjectSpec, StaleClaimError, StateDB, TaskSpec
from dcp.core.engine import OperationRecord
from dcp.server import ControlPlaneApp, WorkerPool


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_bare_and_work(tmp_path: Path) -> tuple[Path, Path, str]:
    bare = tmp_path / "bare.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    _git(work, "config", "user.name", "Test")
    _git(work, "config", "user.email", "test@local")
    (work / "init.txt").write_text("v0\n", encoding="utf-8")
    _git(work, "add", "init.txt")
    _git(work, "commit", "-m", "initial")
    _git(work, "push", "origin", "HEAD:refs/heads/main")
    base_sha = _git(work, "rev-parse", "HEAD")
    return bare, work, base_sha


def _push_branch_commit(
    work: Path,
    base_sha: str,
    branch: str,
    files: dict[str, str],
    message: str,
) -> str:
    _git(work, "checkout", "-B", branch, base_sha)
    for rel, content in files.items():
        p = work / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", message)
    _git(work, "push", "-f", "origin", f"HEAD:refs/heads/{branch}")
    return _git(work, "rev-parse", "HEAD")


def _make_project(bare: Path, *, strategy: str = "squash", review_scope: str | None = None) -> ProjectSpec:
    cfg: dict[str, Any] = {
        "merge": {
            "strategy": strategy,
            "target_branch": "main",
            "local_only": True,
            "allow_authorized_skip_ci": True,
        },
        "verify": {
            "executor": "local_sandbox",
            "repo_path": str(bare),
            "commands": [{"name": "ok", "cmd": ["python3", "-c", "print('ok')"]}],
        },
    }
    if review_scope is not None:
        cfg.setdefault("review", {})["post_land"] = {"review_scope": review_scope}
    return ProjectSpec(
        project_id="demo",
        provider="local",
        host="localhost",
        repository_id="R_demo",
        repository_slug="org/demo",
        default_branch="main",
        adapter="generic.v1",
        config=cfg,
    )


@pytest.mark.parametrize("skip_ci", [False, True])
def test_land_requires_source_commit_before_enqueue(tmp_path: Path, skip_ci: bool) -> None:
    bare, work, base = _init_bare_and_work(tmp_path)
    (work / "change.txt").write_text("change\n")
    _git(work, "add", "change.txt")
    _git(work, "commit", "-m", "unpublished change")
    head = _git(work, "rev-parse", "HEAD")
    spec = _make_project(bare)
    spec.config["merge"]["frozen_migration_prefixes"] = ["frozen"]
    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    app.projects.register(spec)
    body = {"commit_sha": head}
    if skip_ci:
        body["skip_ci_reason"] = "tested locally"
    request = json.dumps(body).encode()

    response = app.dispatch("POST", "/v1/projects/demo/land", raw_body=request)
    assert response.status == 400
    assert head in response.body["message"]
    assert "refs/staging/" in response.body["message"]
    assert not app.ops.list(project_id="demo")
    assert _git(bare, "rev-parse", "main") == base

    _git(work, "push", "origin", "HEAD:refs/staging/test-land")
    retry = app.dispatch("POST", "/v1/projects/demo/land", raw_body=request)
    assert retry.status == 202, retry.body
    assert retry.body["changed_files"] == ["change.txt"]


@pytest.mark.parametrize("supply_token", [True, False])
def test_land_task_rejected_before_git_merge_when_reclaimed_during_verify(tmp_path: Path, supply_token: bool) -> None:
    """Lease expires & Worker B re-claims during verification -> Worker A's land MUST abort BEFORE Git merge."""
    bare, work, base_sha = _init_bare_and_work(tmp_path)
    sha_a = _push_branch_commit(work, base_sha, "feat/worker-a", {"a.py": "VAL = 'A'\n"}, "worker A commit")
    sha_b = _push_branch_commit(work, base_sha, "feat/worker-b", {"a.py": "VAL = 'B'\n"}, "worker B commit")

    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    app.projects.register(_make_project(bare))
    app.tasks.add_task(
        "demo",
        TaskSpec(task_id="T-1", title="Implement a.py", priority=10, owned_paths=("a.py",)),
    )

    started = time.time()
    claim_a = app.tasks.claim_task(
        "demo",
        "T-1",
        owner_thread="worker-A",
        harness="codex",
        lease_seconds=60.0,
        now=started,
    )
    tok_a = claim_a.claim_token
    assert tok_a is not None

    # Submit land while Worker A still owns the valid claim_token
    land_a = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=json.dumps(
            {
                "commit_sha": sha_a,
                "task_id": "T-1",
                **({"claim_token": tok_a} if supply_token else {}),
            }
        ).encode(),
    )
    assert land_a.status == 202, land_a.body
    op_a_id = land_a.body["operation"]["operation_id"]

    # Wrap verifier so lease expires and Worker B claims T-1 DURING Worker A's verification!
    orig_run = app.verifier.run_for_project
    tok_b_holder: dict[str, str | None] = {"tok_b": None}

    def _run_with_mid_verify_reclaim(*args: Any, **kwargs: Any) -> Any:
        res = orig_run(*args, **kwargs)
        expired = app.tasks.expire_task_leases(project_id="demo", now=started + 65)
        assert len(expired) == 1 and expired[0]["task_id"] == "T-1"
        claim_b = app.tasks.claim_task(
            "demo",
            "T-1",
            owner_thread="worker-B",
            harness="antigravity",
            lease_seconds=300.0,
            now=started + 70,
        )
        tok_b_holder["tok_b"] = claim_b.claim_token
        return res

    app.verifier.run_for_project = _run_with_mid_verify_reclaim  # type: ignore[method-assign]
    pool = WorkerPool(app, concurrency=1)
    assert pool.run_once("w-a", run_maintenance=False) is True

    # Worker A's operation MUST fail with ownership error and NEVER mutate main!
    op_a = app.ops.get("demo", op_a_id)
    assert op_a.state == "failed"
    assert op_a.error is not None and op_a.error.startswith("task_ownership_lost:")
    assert isinstance(op_a.result, dict)
    assert op_a.result["delivered"] is False
    assert op_a.result["ownership_lost"] is True
    assert _git(bare, "rev-parse", "refs/heads/main") == base_sha

    # Worker B still owns T-1 with tok_b and active path lease
    tok_b = tok_b_holder["tok_b"]
    assert tok_b is not None and tok_b != tok_a
    t1 = app.tasks.get("demo", "T-1")
    assert t1.state == "claimed"
    assert t1.owner_thread == "worker-B"
    assert t1.claim_token == tok_b
    assert len(app.tasks.active_leases("demo")) == 1

    # Restore verifier and verify Worker B lands cleanly with tok_b
    app.verifier.run_for_project = orig_run  # type: ignore[method-assign]
    land_b = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=json.dumps(
            {
                "commit_sha": sha_b,
                "task_id": "T-1",
                "claim_token": tok_b,
                "skip_ci_reason": "verified",
            }
        ).encode(),
    )
    assert land_b.status == 202, land_b.body
    op_b_id = land_b.body["operation"]["operation_id"]
    assert pool.run_once("w-b", run_maintenance=False) is True

    op_b = app.ops.get("demo", op_b_id)
    assert op_b.state == "succeeded", op_b.error
    new_main = _git(bare, "rev-parse", "refs/heads/main")
    assert new_main != base_sha
    assert _git(bare, "show", f"{new_main}:a.py") == "VAL = 'B'"
    t1_done = app.tasks.get("demo", "T-1")
    assert t1_done.state == "done"
    assert "delivery_fence" not in t1_done.context
    assert app.tasks.active_leases("demo") == []


def test_delivery_fence_protects_from_lease_expiry_and_reclaim_mid_merge(tmp_path: Path) -> None:
    """Active delivery_fence blocks expire_task_leases, concurrent fencing, and claim_task on ready tasks."""
    bare, _work, _base_sha = _init_bare_and_work(tmp_path)
    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    app.projects.register(_make_project(bare))
    app.tasks.add_task(
        "demo",
        TaskSpec(task_id="T-2", title="Fenced claimed task", owned_paths=("src/x.py",)),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(task_id="T-ready", title="Fenced ready task", owned_paths=("src/y.py",)),
    )

    claim = app.tasks.claim_task(
        "demo",
        "T-2",
        owner_thread="worker-A",
        harness="codex",
        lease_seconds=30.0,
        now=1000.0,
    )
    tok = claim.claim_token
    assert tok is not None

    # Acquire delivery fence -> extends claim_lease_until and writes delivery_fence
    fenced = app.tasks.acquire_delivery_fence(
        "demo",
        "T-2",
        claim_token=tok,
        operation_id="op-merge-1",
        commit_sha="a" * 40,
        lease_seconds=300.0,
        now=1010.0,
    )
    assert fenced.claim_lease_until == 1310.0
    assert fenced.context["delivery_fence"]["operation_id"] == "op-merge-1"
    assert fenced.context["delivery_fence"]["expires_at"] == 1310.0

    # Even if claim_lease_until were somehow earlier than now, an active delivery_fence prevents reaping!
    with app.db.write() as conn:
        conn.execute(
            "UPDATE tasks SET claim_lease_until = ? WHERE project_id = 'demo' AND task_id = 'T-2'",
            (1020.0,),
        )
    assert app.tasks.expire_task_leases(project_id="demo", now=1050.0) == []
    still_claimed = app.tasks.get("demo", "T-2")
    assert still_claimed.state == "claimed"
    assert still_claimed.claim_token == tok
    assert len(app.tasks.active_leases("demo")) == 1

    # Different operation cannot steal an active delivery_fence
    with pytest.raises(ConflictError, match="already fenced"):
        app.tasks.acquire_delivery_fence(
            "demo",
            "T-2",
            claim_token=tok,
            operation_id="op-merge-2",
            commit_sha="b" * 40,
            lease_seconds=300.0,
            now=1060.0,
        )

    # Even the original operation cannot renew an expired claim by reacquiring its fence.
    with pytest.raises(StaleClaimError, match="expired"):
        app.tasks.acquire_delivery_fence("demo", "T-2", operation_id="op-merge-1", claim_token=tok,
                                         commit_sha="a" * 40, now=1065)
    app.tasks.heartbeat_task("demo", "T-2", claim_token=tok, lease_seconds=300, now=1070)
    # Same operation can idempotently re-acquire / extend its own delivery_fence
    extended = app.tasks.acquire_delivery_fence(
        "demo",
        "T-2",
        claim_token=tok,
        operation_id="op-merge-1",
        commit_sha="a" * 40,
        lease_seconds=300.0,
        now=1100.0,
    )
    assert extended.context["delivery_fence"]["expires_at"] == 1400.0

    # Releasing with wrong operation_id is a no-op
    app.tasks.release_delivery_fence("demo", "T-2", operation_id="op-wrong", now=1110.0)
    assert app.tasks.get("demo", "T-2").context["delivery_fence"]["operation_id"] == "op-merge-1"

    # Once delivery_fence expires, expire_task_leases reaps and cleans up stale fence
    expired = app.tasks.expire_task_leases(project_id="demo", now=1401.0)
    assert len(expired) == 1 and expired[0]["task_id"] == "T-2"
    reaped = app.tasks.get("demo", "T-2")
    assert reaped.state == "ready"
    assert "delivery_fence" not in reaped.context

    # A ready task fenced for legacy task-linked land cannot be claimed mid-merge
    now_ts = time.time()
    app.tasks.acquire_delivery_fence(
        "demo",
        "T-ready",
        claim_token=None,
        operation_id="op-ready-1",
        commit_sha="c" * 40,
        lease_seconds=300.0,
        now=now_ts,
    )
    assert "T-ready" not in [t.task_id for t in app.tasks.next_ready_tasks("demo")]
    with pytest.raises(ConflictError, match="fenced for active delivery"):
        app.tasks.claim_task("demo", "T-ready", owner_thread="thief", harness="codex", now=now_ts + 1.0)

    # Releasing the fence restores claimability cleanly
    app.tasks.release_delivery_fence("demo", "T-ready", operation_id="op-ready-1", now=now_ts + 2.0)
    assert "T-ready" in [t.task_id for t in app.tasks.next_ready_tasks("demo")]
    claimed_ready = app.tasks.claim_task("demo", "T-ready", owner_thread="owner-ok", harness="codex", now=now_ts + 3.0)
    assert claimed_ready.state == "claimed"


def test_delivery_fence_released_cleanly_when_git_merge_fails(tmp_path: Path) -> None:
    """When merge_local_cas fails before mutating Git, delivery_fence is released cleanly."""
    bare, work, base_sha = _init_bare_and_work(tmp_path)
    sha_main = _push_branch_commit(work, base_sha, "feat/main-edit", {"init.txt": "main-line\n"}, "main edit")
    _git(work, "push", "origin", f"{sha_main}:refs/heads/main")
    sha_conflict = _push_branch_commit(work, base_sha, "feat/conflict", {"init.txt": "conflicting-line\n"}, "conflict")

    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    app.projects.register(_make_project(bare))
    app.tasks.add_task("demo", TaskSpec(task_id="T-3", title="Conflicting edit", owned_paths=("init.txt",)))
    claim = app.tasks.claim_task("demo", "T-3", owner_thread="worker-A", harness="codex")

    resp = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=json.dumps(
            {
                "commit_sha": sha_conflict,
                "task_id": "T-3",
                "claim_token": claim.claim_token,
                "skip_ci_reason": "skip",
            }
        ).encode(),
    )
    assert resp.status == 202, resp.body
    op_id = resp.body["operation"]["operation_id"]

    pool = WorkerPool(app, concurrency=1)
    assert pool.run_once("w-conflict", run_maintenance=False) is True

    op = app.ops.get("demo", op_id)
    assert op.state == "failed"
    assert "merge conflict" in (op.error or "")
    assert _git(bare, "rev-parse", "refs/heads/main") == sha_main

    # Fence MUST be released while Worker A keeps ownership to rebase and retry
    t3 = app.tasks.get("demo", "T-3")
    assert t3.state == "claimed"
    assert t3.claim_token == claim.claim_token
    assert "delivery_fence" not in t3.context


def _land_with_pending_settlement(tmp_path: Path) -> tuple[ControlPlaneApp, Path, OperationRecord]:
    bare, work, base_sha = _init_bare_and_work(tmp_path)
    sha_4 = _push_branch_commit(work, base_sha, "feat/t4", {"f4.py": "X = 4\n"}, "implement T-4")

    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    spec = _make_project(bare)
    spec.config["operator_notify"] = {"enabled": True, "transport": "pull_relay"}
    app.projects.register(spec)
    app.tasks.add_task("demo", TaskSpec(task_id="T-4", title="Core change", owned_paths=("f4.py",)))
    app.tasks.add_task("demo", TaskSpec(task_id="T-5", title="Dependent task", depends_on=("T-4",)))
    assert app.tasks.get("demo", "T-5").state == "pending"

    claim = app.tasks.claim_task(
        "demo",
        "T-4",
        owner_thread="worker-A",
        harness="codex",
        lease_seconds=60.0,
        now=time.time(),
    )

    resp = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=json.dumps(
            {
                "commit_sha": sha_4,
                "task_id": "T-4",
                "claim_token": claim.claim_token,
                "skip_ci_reason": "local pytest ok",
            }
        ).encode(),
    )
    assert resp.status == 202, resp.body
    op_id = resp.body["operation"]["operation_id"]

    # Inject settlement failure AFTER Git merge succeeds
    orig_complete = app.tasks.complete_task

    def _boom_complete(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("simulated sqlite transient write failure")

    app.tasks.complete_task = _boom_complete  # type: ignore[method-assign]
    pool = WorkerPool(app, concurrency=1)
    assert pool.run_once("w-boom", run_maintenance=False) is True

    app.tasks.complete_task = orig_complete
    op = app.ops.get("demo", op_id)
    assert op.state == "uncertain"
    assert app.tasks.active_leases("demo")
    assert _notification_states(app)[f"uncertain_operation:{op_id}"] == "pending"
    assert _git(bare, "rev-parse", "main") != base_sha
    return app, bare, op


def _notification_states(app):
    return {n["dedupe_key"]: n["state"] for n in app.notifications.list_notifications(project_id="demo")}


def _resolve(app, op, *, version="v1", outcome="succeeded", **params):
    body = {"expected_version": op.version, "outcome": outcome, **params}
    return app.dispatch("POST", f"/{version}/projects/demo/operations/{op.operation_id}/resolve",
                        raw_body=json.dumps(body).encode())


def test_merged_pending_settlement_on_complete_task_failure_and_idempotent_recovery(tmp_path: Path) -> None:
    app, bare, op = _land_with_pending_settlement(tmp_path)
    op_id = op.operation_id
    # Git main WAS updated
    landed_main = _git(bare, "rev-parse", "refs/heads/main")
    assert _git(bare, "show", f"{landed_main}:f4.py") == "X = 4"

    # Operation MUST be `uncertain` (NEVER falsely `succeeded`!) with explicit merged_pending_settlement metadata
    assert op.state == "uncertain"
    assert op.error is not None and op.error.startswith("merged_pending_settlement:")
    assert isinstance(op.result, dict)
    assert op.result["delivered"] is True
    assert op.result["settlement_status"] == "merged_pending_settlement"
    assert op.result["merged_commit_sha"] == landed_main
    assert op.result["task_id"] == "T-4"

    # Durable pending settlement persisted in BOTH task context and KV store
    t4_pending = app.tasks.get("demo", "T-4")
    assert t4_pending.state == "claimed"
    assert t4_pending.context["merged_pending_settlement"]["operation_id"] == op_id
    assert t4_pending.context["merged_pending_settlement"]["merged_commit_sha"] == landed_main
    kv_entry = app.db.kv_get("demo", "merged_pending_settlement", f"T-4:{op_id}")
    assert kv_entry is not None and kv_entry[1]["merged_commit_sha"] == landed_main

    # Lease expiry MUST NOT reap a task that is already merged and pending settlement
    assert app.tasks.expire_task_leases(project_id="demo", now=time.time() + 10_000.0) == []

    # Re-landing the same task while pending settlement MUST be blocked (409)
    reland = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=json.dumps(
            {
                "commit_sha": op.payload["commit_sha"],
                "task_id": "T-4",
                "claim_token": op.payload["claim_token"],
                "skip_ci_reason": "retry",
            }
        ).encode(),
    )
    assert reland.status == 409
    assert "merged_pending_settlement" in reland.body["message"]

    # Wrong operation_id cannot settle another operation's pending settlement
    with pytest.raises(ConflictError, match="belongs to operation"):
        app.tasks.settle_pending_merged_task("demo", "T-4", operation_id="op-other")

    # Idempotent recovery replays ONLY task settlement without touching Git!
    app.notifications.enqueue(app.projects.get("demo").spec, event_kind="task_escalated", dedupe_key="alert:T-4",
                              task_id="T-4", headline="Task alert", payload={}, force=True)
    resp = _resolve(app, op, evidence={"checked": True})
    assert resp.status == 200, resp.body
    settled = resp.body["task_settlement"]
    resolved = app.ops.get("demo", op_id)
    assert resolved.state == "succeeded" and resolved.version == op.version + 1
    assert resolved.result["task_settlement"] == settled
    assert resolved.result["merged_commit_sha"] == landed_main
    assert resolved.result["evidence"] == {"checked": True}
    assert _notification_states(app) == {f"uncertain_operation:{op_id}": "suppressed", "alert:T-4": "suppressed"}
    assert settled["already_settled"] is False
    assert settled["state"] == "done"
    assert settled["unblocked"] == ["T-5"]
    assert _git(bare, "rev-parse", "refs/heads/main") == landed_main  # Git untouched!

    t4_done = app.tasks.get("demo", "T-4")
    assert t4_done.state == "done"
    assert "delivery_fence" not in t4_done.context
    assert "merged_pending_settlement" not in t4_done.context
    assert t4_done.context["completion_summary"]["commit_sha"] == landed_main
    assert app.tasks.get("demo", "T-5").state == "ready"
    assert app.tasks.active_leases("demo") == []
    assert app.db.kv_get("demo", "merged_pending_settlement", f"T-4:{op_id}") is None

    assert _resolve(app, op).status == 409
    assert app.ops.get("demo", op_id) == resolved
    assert app.tasks.get("demo", "T-4") == t4_done

    # Second call is a clean idempotent no-op
    settled_again = app.tasks.settle_pending_merged_task("demo", "T-4", operation_id=op_id)
    assert settled_again["already_settled"] is True
    assert settled_again["state"] == "done"
    assert settled_again["unblocked"] == []


def test_merged_pending_settlement_awaiting_acceptance_and_kv_fallback(tmp_path: Path) -> None:
    """When mark_awaiting_acceptance & task-context persistence both fail, KV fallback still enables idempotent settlement."""
    bare, work, base_sha = _init_bare_and_work(tmp_path)
    sha_acc = _push_branch_commit(work, base_sha, "feat/acc", {"acc.py": "ACC = 1\n"}, "reviewed change")

    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    spec = _make_project(bare, review_scope="all")
    spec.config["operator_notify"] = {"enabled": True}
    app.projects.register(spec)
    app.tasks.add_task("demo", TaskSpec(task_id="T-acc", title="Needs acceptance", owned_paths=("acc.py",)))
    app.tasks.add_task("demo", TaskSpec(task_id="dependent", title="Waiting", depends_on=("T-acc",)))
    claim = app.tasks.claim_task("demo", "T-acc", owner_thread="worker-acc", harness="antigravity")

    resp = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=json.dumps(
            {
                "commit_sha": sha_acc,
                "task_id": "T-acc",
                "claim_token": claim.claim_token,
                "skip_ci_reason": "unit tests ok",
            }
        ).encode(),
    )
    assert resp.status == 202, resp.body
    op_id = resp.body["operation"]["operation_id"]

    orig_mark = app.tasks.mark_awaiting_acceptance
    orig_record = app.tasks.record_merged_pending_settlement

    def _boom_mark(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("mark_awaiting_acceptance db error")

    def _boom_record(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("task context write also failed")

    app.tasks.mark_awaiting_acceptance = _boom_mark  # type: ignore[method-assign]
    app.tasks.record_merged_pending_settlement = _boom_record  # type: ignore[method-assign]

    pool = WorkerPool(app, concurrency=1)
    assert pool.run_once("w-acc-boom", run_maintenance=False) is True

    op = app.ops.get("demo", op_id)
    assert op.state == "uncertain"
    assert op.result["settlement_status"] == "merged_pending_settlement"
    assert op.result["task_completion"]["persisted_in_task_context"] is False
    assert op.result["task_completion"]["persisted_in_kv"] is True

    # Restore and replay settlement purely from KV fallback -> transitions to awaiting_acceptance!
    app.tasks.mark_awaiting_acceptance = orig_mark  # type: ignore[method-assign]
    app.tasks.record_merged_pending_settlement = orig_record  # type: ignore[method-assign]

    merged = _git(bare, "rev-parse", "main")
    resp = _resolve(app, op, version="v1", evidence={"target_state": "done"})
    assert resp.status == 200, resp.body
    settled = resp.body["task_settlement"]
    assert _git(bare, "rev-parse", "main") == merged
    assert app.ops.get("demo", op_id).state == "succeeded"
    assert app.tasks.get("demo", "dependent").state == "pending"
    assert _notification_states(app)[f"uncertain_operation:{op_id}"] == "suppressed"
    assert settled["already_settled"] is False
    assert settled["state"] == "awaiting_acceptance"
    t_acc = app.tasks.get("demo", "T-acc")
    assert t_acc.state == "awaiting_acceptance"
    assert "delivery_fence" not in t_acc.context
    assert "merged_pending_settlement" not in t_acc.context
    assert app.tasks.active_leases("demo") == []
    assert app.db.kv_get("demo", "merged_pending_settlement", f"T-acc:{op_id}") is None

    # Idempotent replay
    settled2 = app.tasks.settle_pending_merged_task("demo", "T-acc", operation_id=op_id)
    assert settled2["already_settled"] is True
    assert settled2["state"] == "awaiting_acceptance"


def test_taskless_land_unchanged_and_http_preflight_rejects_stale_or_done_task(tmp_path: Path) -> None:
    """Taskless land stays identical; /land HTTP preflight rejects stale claim_token or done task fast."""
    bare, work, base_sha = _init_bare_and_work(tmp_path)
    sha_no_task = _push_branch_commit(work, base_sha, "feat/taskless", {"README.md": "# Hi\n"}, "taskless commit")

    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    app.projects.register(_make_project(bare))

    # 1. Taskless land works identically
    r_tl = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=json.dumps({"commit_sha": sha_no_task, "skip_ci_reason": "docs"}).encode(),
    )
    assert r_tl.status == 202, r_tl.body
    pool = WorkerPool(app, concurrency=1)
    assert pool.run_once("w-tl", run_maintenance=False) is True
    op_tl = app.ops.get("demo", r_tl.body["operation"]["operation_id"])
    assert op_tl.state == "succeeded"
    assert op_tl.result["task_completion"] is None
    main_after_tl = _git(bare, "rev-parse", "refs/heads/main")
    assert main_after_tl != base_sha

    # 2. Stale claim_token fails fast with 409 at /land
    app.tasks.add_task("demo", TaskSpec(task_id="T-preflight", title="Preflight test"))
    claim = app.tasks.claim_task("demo", "T-preflight", owner_thread="w1", harness="codex")
    r_stale = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=json.dumps(
            {
                "commit_sha": sha_no_task,
                "task_id": "T-preflight",
                "claim_token": "ct-wrong-token",
                "skip_ci_reason": "docs",
            }
        ).encode(),
    )
    assert r_stale.status == 409
    assert r_stale.body["error"] == StaleClaimError.code

    # 3. Done task fails fast with 409 at /land
    app.tasks.complete_task("demo", "T-preflight", expected_claim_token=claim.claim_token)
    r_done = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=json.dumps(
            {
                "commit_sha": sha_no_task,
                "task_id": "T-preflight",
                "skip_ci_reason": "docs",
            }
        ).encode(),
    )
    assert r_done.status == 409
    assert "already 'done'" in r_done.body["message"]


def test_resolve_checks_current_catalog_and_prepared_merge_on_advanced_branch(tmp_path, monkeypatch):
    from test_partial_goal_award import watch_catalog_io
    from test_task_track_contract import _inline_catalog

    app, bare, op = _land_with_pending_settlement(tmp_path)
    spec = app.projects.get("demo").spec
    receipt = app.tasks.get("demo", "T-4").context["merged_pending_settlement"]
    del receipt["summary"]
    _replace_pending_receipt(app, op, receipt)
    spec.config["goal_catalog"] = {"inline": _inline_catalog("T-4")}
    merged = op.result["merged_commit_sha"]
    _git(tmp_path / "work", "fetch", "origin", "main")
    tip = _push_branch_commit(tmp_path / "work", merged, "main", {"later": "later"}, "advance main")
    with app.db.write() as conn:
        conn.execute("UPDATE merge_intents SET state='pending', resulting_head_sha=NULL WHERE intent_id=?",
                     (f"mi:{op.operation_id}",))
    changed = False
    def add_catalog_before_settlement(calls):
        nonlocal changed
        if not changed:
            changed = True
            app.projects.update_config(spec)

    with watch_catalog_io(monkeypatch, app.db, before_write=add_catalog_before_settlement) as calls:
        response = _resolve(app, op)
        assert changed and calls["git"] and calls["loads"]
    assert response.status == 200, response.body
    assert response.body["task_settlement"]["state"] == "awaiting_acceptance"
    task = app.tasks.get("demo", "T-4")
    assert task.state == "awaiting_acceptance"
    assert task.context["completion_summary"]["awaiting_goal_items"] == ["OPS-01"]
    assert task.context["completion_summary"]["commit_sha"] == merged
    assert app.tasks.get("demo", "T-5").state == "pending"
    assert app.tasks.active_leases("demo") == []
    assert "merged_pending_settlement" not in task.context
    assert app.db.kv_get("demo", "merged_pending_settlement", f"T-4:{op.operation_id}") is None
    assert _notification_states(app)[f"uncertain_operation:{op.operation_id}"] == "suppressed"
    assert _git(bare, "rev-parse", "main") == tip
    with app.db.read() as conn:
        intent = conn.execute("SELECT state, resulting_head_sha FROM merge_intents WHERE intent_id=?",
                              (f"mi:{op.operation_id}",)).fetchone()
        assert tuple(intent) == ("merged", merged)


def _replace_pending_receipt(app, op, receipt):
    app.tasks.update_task_context("demo", "T-4", {"merged_pending_settlement": receipt})
    key = f"T-4:{op.operation_id}"
    if receipt is None:
        with app.db.write() as conn:
            conn.execute("DELETE FROM kv_state WHERE project_id=? AND namespace=? AND key=?",
                         ("demo", "merged_pending_settlement", key))
    else:
        app.db.kv_cas_put("demo", "merged_pending_settlement", key, receipt)


@pytest.mark.parametrize("fault", [
    "missing_receipt", "missing_target", "invalid_target", "missing_intent", "unprepared_intent",
    "ref_rewound", "wrong_source", "wrong_merge", "wrong_branch", "stale_fence", "stale_claim",
    "stale_version", "conflicting_receipts", "failed", "queued", "cancelled", "notification_write",
])
def test_resolve_refuses_inconsistent_evidence_and_rolls_back(tmp_path, fault):
    app, bare, op = _land_with_pending_settlement(tmp_path)
    key = f"T-4:{op.operation_id}"
    receipt = app.db.kv_get("demo", "merged_pending_settlement", key)[1]
    if fault == "missing_receipt":
        _replace_pending_receipt(app, op, None)
        with pytest.raises(ConflictError, match="merged_pending_settlement"):
            app.tasks.settle_pending_merged_task("demo", "T-4", operation_id=op.operation_id, strict=True,
                                                target_state="done", summary=receipt["summary"])
    elif fault == "conflicting_receipts":
        app.db.kv_cas_put("demo", "merged_pending_settlement", key, {**receipt, "target_state": "awaiting_acceptance"})
    elif fault in {"missing_target", "invalid_target", "wrong_source", "wrong_merge", "wrong_branch",
                   "stale_fence", "stale_claim"}:
        if fault == "missing_target":
            del receipt["target_state"]
        else:
            field, value = {
                "invalid_target": ("target_state", "ready"), "wrong_source": ("commit_sha", "a" * 40),
                "wrong_merge": ("merged_commit_sha", "b" * 40), "wrong_branch": ("target_branch", "other"),
                "stale_fence": ("fence_token", "obsolete"), "stale_claim": ("claim_token", "obsolete"),
            }[fault]
            receipt[field] = value
        _replace_pending_receipt(app, op, receipt)
    elif fault == "ref_rewound":
        _git(bare, "update-ref", "refs/heads/main", op.payload["authoritative_base_sha"])
    elif fault in ("missing_intent", "unprepared_intent", "notification_write"):
        with app.db.write() as conn:
            if fault == "missing_intent":
                conn.execute("DELETE FROM merge_intents WHERE intent_id=?", (f"mi:{op.operation_id}",))
            elif fault == "unprepared_intent":
                conn.execute("UPDATE merge_intents SET state='pending', expected_result_sha=NULL WHERE intent_id=?",
                             (f"mi:{op.operation_id}",))
            else:
                # Fail after the task transition and operation CAS to exercise rollback of both.
                conn.execute("CREATE TRIGGER fail_suppression BEFORE UPDATE ON operator_notifications "
                             "BEGIN SELECT RAISE(ABORT, 'injected notification failure'); END")

    task = app.tasks.get("demo", "T-4")
    kv = app.db.kv_get("demo", "merged_pending_settlement", key)
    tip = _git(bare, "rev-parse", "main")
    leases = app.tasks.active_leases("demo")
    outcome = fault if fault in ("failed", "queued", "cancelled") else "succeeded"
    resp = _resolve(app, op, outcome=outcome, expected_version=op.version - (fault == "stale_version"),
                    target_state="done", summary=receipt["summary"], evidence={"target_state": "done", "verified": True})
    if fault == "notification_write":
        assert resp.status == 500
    else:
        assert resp.status in (400, 409), resp.body
        assert resp.body["message"]
    assert app.ops.get("demo", op.operation_id) == op
    assert app.tasks.get("demo", "T-4") == task
    assert app.tasks.get("demo", "T-5").state == "pending"
    assert app.tasks.active_leases("demo") == leases
    assert app.db.kv_get("demo", "merged_pending_settlement", key) == kv
    assert _notification_states(app)[f"uncertain_operation:{op.operation_id}"] == "pending"
    assert _git(bare, "rev-parse", "main") == tip


def test_resolve_recognizes_task_already_settled_by_same_operation(tmp_path):
    app, bare, op = _land_with_pending_settlement(tmp_path)
    app.tasks.settle_pending_merged_task("demo", "T-4", operation_id=op.operation_id)
    before = app.tasks.get("demo", "T-4")
    resp = _resolve(app, op)
    assert resp.status == 200, resp.body
    assert resp.body["task_settlement"]["already_settled"] is True
    assert app.tasks.get("demo", "T-4") == before
    assert app.ops.get("demo", op.operation_id).state == "succeeded"
    assert _git(bare, "rev-parse", "main") == op.result["merged_commit_sha"]
