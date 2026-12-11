"""Comprehensive tests for PIPE-36: AI acceptance concurrency, smart cohort coalescing,
event-driven immediate failover/circuit-breaker/transient retry, fingerprint-bound
checkpoint resume, incremental per-task settlement, task-scoped concurrent leases,
heartbeat renewal, and --drain backlog mode.
"""

from __future__ import annotations

import argparse
import io
import json
import threading
import time
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from dcp.cli.acceptance import _post_apply_verdicts_with_retry, run_acceptance_review_batch
from dcp.cli.client import _LocalAppClient
from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.executors import (
    AcceptanceCheckpointStore,
    ReviewerProfile,
    acceptance_batch_policy,
    compute_review_snapshot_fingerprint,
    plan_review_cohorts,
    run_per_task_reviewers_parallel,
)
from dcp.server import ControlPlaneApp


def _three_profiles() -> dict[str, ReviewerProfile]:
    return {
        "claude_opus_high": ReviewerProfile("claude_opus_high", "agy", "claude-opus-5-5-high", "high", family="claude"),
        "gemini_neon_high": ReviewerProfile("gemini_neon_high", "agy", "gemini-4-neon-high", "high", family="gemini"),
        "codex_astra_high": ReviewerProfile("codex_astra_high", "codex", "gpt-6.2-astra", "high", family="gpt"),
    }


def _extract_tids_under_review(prompt: str) -> list[str]:
    marker = "\n<tasks_under_review>\n"
    body = prompt.rsplit(marker, 1)[1].split("\n</tasks_under_review>", 1)[0] if marker in prompt else prompt
    tids: list[str] = []
    for line in body.splitlines():
        if line.startswith("### Task `"):
            tid = line.split("`", 2)[1].strip()
            if tid:
                tids.append(tid)
    return tids


def _ok_multi_run(profile: ReviewerProfile, tids: list[str], *, verdict: str = "pass") -> dict[str, Any]:
    return {
        "ok": True,
        "profile": profile.to_dict(),
        "prompt_sha256": "deadbeef",
        "elapsed_s": 0.1,
        "error": None,
        "error_info": None,
        "payload": {
            "results": [
                {
                    "task_id": tid,
                    "verdict": verdict,
                    "summary": f"{tid} verified by {profile.profile_id}",
                    "findings": [],
                    "questions": [],
                }
                for tid in tids
            ],
            "out_of_scope_proposals": [],
        },
    }


def _err_run(profile: ReviewerProfile, error: str) -> dict[str, Any]:
    return {
        "ok": False,
        "profile": profile.to_dict(),
        "prompt_sha256": "deadbeef",
        "elapsed_s": 0.05,
        "error": error,
        "payload": None,
    }


def _setup_app(tmp_path: Path, *, extra_acc: dict[str, Any] | None = None) -> ControlPlaneApp:
    db = StateDB(tmp_path / "state.sqlite3")
    app = ControlPlaneApp(db)
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="local",
            repository_id="demo",
            repository_slug="local/demo",
            default_branch="main",
            adapter="generic.v1",
            config={
                "review": {"post_land": {
                    "batch_size": 2,
                    "max_workers": 6,
                    "max_wait_hours": 6.0,
                    "allow_partial_pass": False,
                    "min_valid_reviewers": 2,
                    "coalesce_enabled": True,
                    "coalesce_max_tasks": 3,
                    "coalesce_max_paths": 16,
                    **(extra_acc or {}),
                }}
            },
        )
    )
    return app


def _add_task(
    app: ControlPlaneApp,
    task_id: str,
    *,
    paths: tuple[str, ...] = (),
    labels: tuple[str, ...] = (),
    commit_sha: str = "a" * 40,
    author_model: str = "gpt-6.2",
) -> None:
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id=task_id,
            title=f"Task {task_id}",
            acceptance=("AC-1",),
            owned_paths=paths,
            labels=labels,
            description=f"Spec for {task_id}",
        ),
    )
    app.tasks.update_task_context("demo", task_id, {"author_model": author_model})
    app.tasks.mark_awaiting_acceptance("demo", task_id, summary={"commit_sha": commit_sha})


def _make_cli_args(
    workdir: Path,
    *,
    force: bool = True,
    tasks: str | None = None,
    max_tasks: int | None = None,
    max_workers: int | None = None,
    no_coalesce: bool = False,
    coalesce_max_tasks: int | None = None,
    transient_retries: int | None = None,
    no_resume: bool = False,
    checkpoint_dir: Path | None = None,
    drain: bool = False,
    max_batches: int = 5,
    no_incremental_settle: bool = False,
    dry_run: bool = False,
    reviewers: str | None = None,
) -> argparse.Namespace:
    return argparse.Namespace(
        force=force,
        tasks=tasks,
        max_tasks=max_tasks,
        max_workers=max_workers,
        no_coalesce=no_coalesce,
        coalesce_max_tasks=coalesce_max_tasks,
        transient_retries=transient_retries,
        no_resume=no_resume,
        checkpoint_dir=checkpoint_dir,
        drain=drain,
        max_batches=max_batches,
        no_incremental_settle=no_incremental_settle,
        workdir=workdir,
        skip_commit_check=True,
        reviewers=reviewers,
        dry_run=dry_run,
        no_auto_award=False,
    )


# ---------------------------------------------------------------------------
# 1. Smart project-agnostic cohort planner & policy controls
# ---------------------------------------------------------------------------


def test_plan_review_cohorts_affinity_caps_and_solo_guards() -> None:
    pol = acceptance_batch_policy({})
    assert pol["max_workers"] == 6
    assert pol["coalesce_enabled"] is True
    assert pol["coalesce_max_tasks"] == 3
    assert pol["coalesce_max_paths"] == 16
    assert pol["run_lease_ttl_sec"] == 180
    assert pol["heartbeat_interval_sec"] == 45

    packets = [
        {
            "task_id": "RES-1",
            "title": "Research feature",
            "owned_paths": [f"src/pkg/research/mod_{i}.py" for i in range(10)],
            "labels": ["layer:L5"],
        },
        {
            "task_id": "OPS-11",
            "title": "Broker core fix",
            "owned_paths": [
                "src/pkg/execution/broker.py",
                "src/pkg/execution/order_ops.py",
                "src/pkg/execution/wave_ops.py",
                *[f"src/pkg/execution/extra_{i}.py" for i in range(8)],
            ],
            "labels": ["layer:L7"],
        },
        {
            "task_id": "OPS-17",
            "title": "Broker index optimization",
            "owned_paths": [
                "src/pkg/execution/broker.py",
                "src/pkg/execution/order_ops.py",
                "src/pkg/execution/wave_ops.py",
                "tests/execution/test_broker.py",
                "tests/execution/test_index.py",
            ],
            "labels": ["layer:L7"],
        },
        {
            "task_id": "OPS-18",
            "title": "Client supervisor",
            "owned_paths": [f"apps/client/sup_{i}.py" for i in range(8)],
            "labels": ["layer:L7"],
        },
        {
            "task_id": "OPS-13",
            "title": "Client storage",
            "owned_paths": ["apps/client/sup_0.py", "apps/client/storage.py", "apps/client/test_storage.py"],
            "labels": ["layer:L7"],
        },
        {
            "task_id": "OPS-14",
            "title": "Client bundle",
            "owned_paths": [f"apps/client/bundle_{i}.py" for i in range(5)],
            "labels": ["layer:L7"],
        },
        {
            "task_id": "OPS-LOCKED",
            "title": "High-round locked rework",
            "owned_paths": ["apps/client/sup_0.py"],
            "labels": ["layer:L7"],
            "review_reject_count": 2,
        },
        {
            "task_id": "OPS-PATHLESS",
            "title": "Task without owned_paths",
            "owned_paths": [],
            "labels": ["layer:L7"],
        },
    ]

    cohorts = plan_review_cohorts(packets, coalesce_enabled=True, max_tasks=3, max_paths=16, max_prompt_chars=18000)
    groups = [[p["task_id"] for p in c] for c in cohorts]
    assert ["RES-1"] in groups
    # OPS-11 (11 paths) + OPS-17 (5 paths, 3 overlapping -> 13 unique <= 16) merge together!
    assert ["OPS-11", "OPS-17"] in groups
    # OPS-18 (8) + OPS-13 (3, 1 overlapping) + OPS-14 (5) = 15 unique <= 16 -> merge into 3-task cohort!
    assert ["OPS-18", "OPS-13", "OPS-14"] in groups
    # High-round locked task & pathless task MUST stay strictly solo!
    assert ["OPS-LOCKED"] in groups
    assert ["OPS-PATHLESS"] in groups

    # Disabling coalesce keeps all 8 tasks solo
    solo = plan_review_cohorts(packets, coalesce_enabled=False)
    assert len(solo) == len(packets)
    assert all(len(c) == 1 for c in solo)


# ---------------------------------------------------------------------------
# 2. Event-driven zero-barrier immediate failover + in-run circuit breaker
# ---------------------------------------------------------------------------


def test_event_driven_immediate_failover_without_wave_barrier_and_circuit_breaker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profs = _three_profiles()
    gemini_release = threading.Event()
    codex_started_before_gemini_finished = threading.Event()
    claude_calls: list[str] = []

    def fake_run(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        tids = _extract_tids_under_review(prompt)
        if profile.profile_id == "claude_opus_high":
            claude_calls.extend(tids)
            return _err_run(profile, "RESOURCE_EXHAUSTED: individual quota reached")
        if profile.profile_id == "gemini_neon_high":
            # Block until failover codex actually starts while gemini is STILL running!
            gemini_release.wait(timeout=3.0)
            return _ok_multi_run(profile, tids, verdict="pass")
        if profile.profile_id == "codex_astra_high":
            codex_started_before_gemini_finished.set()
            gemini_release.set()
            return _ok_multi_run(profile, tids, verdict="pass")
        raise AssertionError(f"unexpected profile {profile.profile_id}")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_run)

    packets = [
        {"task_id": "T-1", "title": "First", "acceptance": ["A"], "author_family": "gpt"},
        {"task_id": "T-2", "title": "Second", "acceptance": ["B"], "author_family": "gpt"},
    ]
    profiles_by_task = {
        "T-1": [profs["claude_opus_high"], profs["gemini_neon_high"]],
        "T-2": [profs["claude_opus_high"], profs["gemini_neon_high"]],
    }

    # max_workers=2 forces T-2's claude job to sit in ready_queue while T-1 runs -> exercises circuit breaker!
    runs = run_per_task_reviewers_parallel(
        list(profs.values()),
        project_id="demo",
        task_packets=packets,
        workdir=tmp_path,
        profiles_by_task=profiles_by_task,
        available_profiles=profs,
        max_workers=2,
        author_families_by_task={"T-1": "gpt", "T-2": "gpt"},
    )

    assert codex_started_before_gemini_finished.is_set(), (
        "failover codex must start immediately without waiting for slow gemini wave barrier!"
    )
    # Circuit breaker tripped on T-1 quota_exhausted -> T-2 MUST skip invoking claude subprocess altogether!
    assert claude_calls == ["T-1"]
    codex_entry = next(r for r in runs if r["profile"]["id"] == "codex_astra_high")
    assert codex_entry["ok"] is True
    assert sorted(res["task_id"] for res in codex_entry["payload"]["results"]) == ["T-1", "T-2"]


# ---------------------------------------------------------------------------
# 3. In-slot transient retry + cohort split-fallback on timeout & omission
# ---------------------------------------------------------------------------


def test_transient_retry_recovers_same_slot_without_failover(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profs = _three_profiles()
    attempts: dict[str, int] = {}

    def fake_run(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        tids = _extract_tids_under_review(prompt)
        attempts[profile.profile_id] = attempts.get(profile.profile_id, 0) + 1
        if profile.profile_id == "claude_opus_high" and attempts["claude_opus_high"] == 1:
            return _err_run(profile, "failed to start conversation: empty conversation id")
        return _ok_multi_run(profile, tids, verdict="pass")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_run)

    runs = run_per_task_reviewers_parallel(
        [profs["claude_opus_high"], profs["gemini_neon_high"]],
        project_id="demo",
        task_packets=[{"task_id": "T-retry", "title": "Transient", "acceptance": ["A"]}],
        workdir=tmp_path,
        available_profiles=profs,
        max_transient_retries=1,
        transient_retry_delay_sec=0.0,
    )

    assert attempts["claude_opus_high"] == 2
    assert attempts["gemini_neon_high"] == 1
    assert "codex_astra_high" not in attempts
    assert all(r["ok"] is True for r in runs)


def test_cohort_split_fallback_on_timeout_and_partial_omission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profs = _three_profiles()
    calls: list[tuple[str, tuple[str, ...]]] = []
    checkpointed: list[tuple[str, str]] = []

    def fake_run(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        tids = _extract_tids_under_review(prompt)
        calls.append((profile.profile_id, tuple(tids)))
        if profile.profile_id == "claude_opus_high" and len(tids) > 1:
            # Multi-task cohort times out -> engine MUST split into solo [T-1] and [T-2]
            return _err_run(profile, "timeout after 630s")
        if profile.profile_id == "gemini_neon_high" and len(tids) > 1:
            # Multi-task cohort omits T-2 -> engine MUST keep T-1 and retry ONLY T-2 solo!
            return _ok_multi_run(profile, [tids[0]], verdict="pass")
        return _ok_multi_run(profile, tids, verdict="pass")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_run)

    packets = [
        {"task_id": "OPS-1", "title": "Shared A", "owned_paths": ["apps/client/a.py"], "acceptance": ["A"]},
        {"task_id": "OPS-2", "title": "Shared B", "owned_paths": ["apps/client/a.py", "apps/client/b.py"], "acceptance": ["B"]},
    ]
    cohort_plan: list[dict[str, Any]] = []
    runs = run_per_task_reviewers_parallel(
        [profs["claude_opus_high"], profs["gemini_neon_high"]],
        project_id="demo",
        task_packets=packets,
        workdir=tmp_path,
        available_profiles=profs,
        coalesce_enabled=True,
        coalesce_max_tasks=3,
        on_slot_complete=lambda tid, pid, _orig, _r: checkpointed.append((tid, pid)),
        cohort_plan_out=cohort_plan,
    )

    assert {"profile_id": "claude_opus_high", "task_ids": ["OPS-1", "OPS-2"]} in cohort_plan
    assert {"profile_id": "gemini_neon_high", "task_ids": ["OPS-1", "OPS-2"]} in cohort_plan

    # Claude timed out on merged cohort -> split into solo OPS-1 and solo OPS-2
    assert ("claude_opus_high", ("OPS-1", "OPS-2")) in calls
    assert ("claude_opus_high", ("OPS-1",)) in calls
    assert ("claude_opus_high", ("OPS-2",)) in calls

    # Gemini returned OPS-1 from merged cohort & omitted OPS-2 -> re-ran ONLY OPS-2 solo, never OPS-1!
    assert ("gemini_neon_high", ("OPS-1", "OPS-2")) in calls
    assert ("gemini_neon_high", ("OPS-2",)) in calls
    assert ("gemini_neon_high", ("OPS-1",)) not in calls

    assert sorted(checkpointed) == [
        ("OPS-1", "claude_opus_high"),
        ("OPS-1", "gemini_neon_high"),
        ("OPS-2", "claude_opus_high"),
        ("OPS-2", "gemini_neon_high"),
    ]
    for r in runs:
        assert r["ok"] is True
        assert sorted(x["task_id"] for x in r["payload"]["results"]) == ["OPS-1", "OPS-2"]


# ---------------------------------------------------------------------------
# 4. Checkpoint Store & End-to-End Interrupt/Resume across runs
# ---------------------------------------------------------------------------


def test_checkpoint_store_fingerprint_ttl_and_cli_resume_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 4a. Direct store invariants: atomic save, fingerprint invalidation, TTL expiry, clear
    ckpt_dir = tmp_path / "ckpts"
    store = AcceptanceCheckpointStore(ckpt_dir, "demo", ttl_sec=600.0)
    profs = _three_profiles()
    fp1 = compute_review_snapshot_fingerprint({"commit_sha": "1" * 40, "acceptance_sha256": "abc", "node_ids": []})
    fp2 = compute_review_snapshot_fingerprint({"commit_sha": "2" * 40, "acceptance_sha256": "abc", "node_ids": []})

    store.save_slot("T-ck", fp1, "gemini_neon_high", _ok_multi_run(profs["gemini_neon_high"], ["T-ck"]), now=1000.0)
    assert "gemini_neon_high" in store.load_task_slots("T-ck", fp1, now=1100.0)
    # Fingerprint mismatch automatically invalidates cached slot
    assert store.load_task_slots("T-ck", fp2, now=1100.0) == {}
    # Expired TTL ignores cached slot & prunes file
    assert store.load_task_slots("T-ck", fp1, now=2000.0) == {}
    assert store.prune_expired(now=2000.0) == 1
    assert not store.task_path("T-ck").exists()

    # 4b. End-to-end CLI resume:
    # Run 1: gemini succeeds (saved to checkpoint), claude hits quota (codex disabled) -> deferred_infra_retry.
    # Run 2: gemini MUST be resumed from checkpoint (0 calls!), only claude runs -> settles DONE and deletes checkpoint!
    app = _setup_app(
        tmp_path / "app",
        extra_acc={
            "batch_size": 1,
            "disabled_reviewers": ["codex_astra_high"],
            "allow_partial_pass": False,
            "min_valid_reviewers": 2,
        },
    )
    _add_task(app, "T-res", paths=("src/pkg/mod/a.py",))
    client = _LocalAppClient(app)

    run1_calls: list[str] = []

    def fake_run1(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        run1_calls.append(profile.profile_id)
        if profile.profile_id == "claude_opus_high":
            return _err_run(profile, "RESOURCE_EXHAUSTED: individual quota reached")
        return _ok_multi_run(profile, _extract_tids_under_review(prompt), verdict="pass")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_run1)
    out1: list[Any] = []
    rc1 = run_acceptance_review_batch(
        project_id="demo",
        args=_make_cli_args(tmp_path, checkpoint_dir=ckpt_dir, force=True),
        client=client,
        emit=out1.append,
    )
    assert rc1 == 0
    assert sorted(run1_calls) == ["claude_opus_high", "gemini_neon_high"]
    assert out1[-1]["summary"]["settlements"]["T-res"]["action"] == "deferred_infra_retry"
    assert app.tasks.get("demo", "T-res").state == "awaiting_acceptance"
    # Checkpoint MUST remain on disk for the successful gemini slot!
    assert store.task_path("T-res").is_file()

    # Clear backoff window & recover claude quota, then re-run
    app.tasks.update_task_context("demo", "T-res", {"acceptance_infra_backoff": None})
    run2_calls: list[str] = []

    def fake_run2(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        run2_calls.append(profile.profile_id)
        return _ok_multi_run(profile, _extract_tids_under_review(prompt), verdict="pass")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_run2)
    out2: list[Any] = []
    rc2 = run_acceptance_review_batch(
        project_id="demo",
        args=_make_cli_args(tmp_path, checkpoint_dir=ckpt_dir, force=True),
        client=client,
        emit=out2.append,
    )
    assert rc2 == 0
    # Gemini was resumed from checkpoint with ZERO redundant calls!
    assert run2_calls == ["claude_opus_high"]
    assert out2[-1]["resumed_slots"] == 1
    assert out2[-1]["summary"]["settlements"]["T-res"]["action"] == "accepted"
    assert app.tasks.get("demo", "T-res").state == "done"
    # Terminal settlement clears local checkpoint automatically
    assert not store.task_path("T-res").exists()


# ---------------------------------------------------------------------------
# 5. Incremental per-task settlement + apply-verdicts network retry
# ---------------------------------------------------------------------------


def test_incremental_per_task_settlement_and_apply_verdicts_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _setup_app(tmp_path, extra_acc={"batch_size": 2, "coalesce_enabled": False})
    _add_task(app, "T-fast", paths=("src/a/one.py",))
    _add_task(app, "T-slow", paths=("src/b/two.py",))
    client = _LocalAppClient(app)

    fast_settled_observed_while_slow_running = threading.Event()

    def fake_run(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        tids = _extract_tids_under_review(prompt)
        if tids == ["T-slow"]:
            # Wait briefly until T-fast has ALREADY been incrementally settled to `done`!
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline:
                if app.tasks.get("demo", "T-fast").state == "done":
                    fast_settled_observed_while_slow_running.set()
                    break
                time.sleep(0.02)
        return _ok_multi_run(profile, tids, verdict="pass")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_run)
    out: list[Any] = []
    rc = run_acceptance_review_batch(
        project_id="demo",
        args=_make_cli_args(tmp_path, force=True, no_coalesce=True),
        client=client,
        emit=out.append,
    )
    assert rc == 0
    assert fast_settled_observed_while_slow_running.is_set(), (
        "T-fast must settle incrementally to done while T-slow is still running!"
    )
    assert out[-1]["incremental"] is True
    assert app.tasks.get("demo", "T-fast").state == "done"
    assert app.tasks.get("demo", "T-slow").state == "done"

    # Also verify _post_apply_verdicts_with_retry recovers from transient 503 & URLError
    flaky_attempts = {"n": 0}

    class _FlakyClient:
        def request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
            flaky_attempts["n"] += 1
            if flaky_attempts["n"] == 1:
                raise urllib.error.URLError("temporary dns glitch")
            if flaky_attempts["n"] == 2:
                raise urllib.error.HTTPError(
                    url="https://dcp.example/apply",
                    code=503,
                    msg="Service Unavailable",
                    hdrs=None,  # type: ignore[arg-type]
                    fp=io.BytesIO(b'{"error":"temporary"}'),
                )
            return {"ok": True, "attempt": flaky_attempts["n"]}

    res = _post_apply_verdicts_with_retry(_FlakyClient(), "demo", {"run_id": "r1"}, max_attempts=3, retry_delays=(0.0, 0.0))
    assert res == {"ok": True, "attempt": 3}


# ---------------------------------------------------------------------------
# 6. Server task-scoped concurrent leases, heartbeat renewal, and rekey
# ---------------------------------------------------------------------------


def test_server_task_scoped_concurrent_leases_heartbeat_and_rekey(tmp_path: Path) -> None:
    app = _setup_app(tmp_path, extra_acc={"batch_size": 2})
    for tid in ("T-A", "T-B", "T-C", "T-D"):
        _add_task(app, tid)

    # Run A claims T-A
    r_a = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/run-state",
        raw_body=json.dumps({"status": "running", "run_id": "run-A", "task_ids": ["T-A"], "ttl_sec": 180}).encode(),
    )
    assert r_a.status == 200 and r_a.body["claimed"] is True

    # Run B claims disjoint [T-B, T-C] concurrently -> MUST succeed!
    r_b = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/run-state",
        raw_body=json.dumps({"status": "running", "run_id": "run-B", "task_ids": ["T-B", "T-C"], "ttl_sec": 180}).encode(),
    )
    assert r_b.status == 200 and r_b.body["claimed"] is True

    # Status reports union [T-A, T-B, T-C] in_progress and leaves only T-D in pending queue
    st = app._acceptance_status_dict("demo")
    assert sorted(st["in_progress"]["task_ids"]) == ["T-A", "T-B", "T-C"]
    assert len(st["in_progress"]["active_runs"]) == 2
    assert st["trigger"]["task_ids"] == ["T-D"]

    # Run C tries overlapping [T-B, T-D] -> MUST fail closed with 409!
    r_c = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/run-state",
        raw_body=json.dumps({"status": "running", "run_id": "run-C", "task_ids": ["T-B", "T-D"], "ttl_sec": 180}).encode(),
    )
    assert r_c.status == 409
    assert r_c.body["conflicting_task_ids"] == ["T-B"]

    # Heartbeat refreshes Run B's expires_at while preserving frozen snapshots
    old_exp = r_b.body["run"]["expires_at"]
    r_hb = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/run-state",
        raw_body=json.dumps(
            {"status": "running", "run_id": "run-B", "task_ids": ["T-B", "T-C"], "ttl_sec": 300, "heartbeat": True}
        ).encode(),
    )
    assert r_hb.status == 200 and r_hb.body["heartbeat"] is True
    assert r_hb.body["run"]["expires_at"] > old_exp

    # Incremental settle of ONLY T-B trims T-B from Run B while keeping T-C and Run A's T-A active!
    profs = _three_profiles()
    r_settle_b = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/apply-verdicts",
        raw_body=json.dumps(
            {
                "run_id": "run-B",
                "task_ids": ["T-B"],
                "reviewer_runs": [
                    _ok_multi_run(profs["claude_opus_high"], ["T-B"]),
                    _ok_multi_run(profs["gemini_neon_high"], ["T-B"]),
                ],
            }
        ).encode(),
    )
    assert r_settle_b.status == 200
    assert app.tasks.get("demo", "T-B").state == "done"
    st_mid = app._acceptance_status_dict("demo")
    assert sorted(st_mid["in_progress"]["task_ids"]) == ["T-A", "T-C"]

    # Rekeying T-C inside active_runs updates both top-level and active_runs seamlessly
    app.tasks.rekey_local_task("demo", "T-C", "OPS-99")
    kv_after_rekey = app.db.kv_get("demo", "acceptance_review", "in_progress")
    assert kv_after_rekey is not None
    assert "OPS-99" in kv_after_rekey[1]["task_ids"]
    assert "OPS-99" in kv_after_rekey[1]["active_runs"]["run-B"]["task_ids"]

    # Releasing Run A leaves Run B intact; releasing Run B transitions to idle
    r_idle_a = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/run-state",
        raw_body=json.dumps({"status": "idle", "run_id": "run-A"}).encode(),
    )
    assert r_idle_a.status == 200 and r_idle_a.body["released"] is True
    assert r_idle_a.body["in_progress"]["status"] == "running"
    assert r_idle_a.body["in_progress"]["task_ids"] == ["OPS-99"]

    r_idle_b = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/run-state",
        raw_body=json.dumps({"status": "idle", "run_id": "run-B"}).encode(),
    )
    assert r_idle_b.status == 200 and r_idle_b.body["released"] is True
    assert r_idle_b.body["in_progress"]["status"] == "idle"


# ---------------------------------------------------------------------------
# 7. --drain continuous backlog mode
# ---------------------------------------------------------------------------


def test_cli_drain_mode_consumes_multiple_batches_until_backlog_cleared(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _setup_app(tmp_path, extra_acc={"batch_size": 2})
    for i in range(1, 6):
        _add_task(app, f"OPS-{i}", paths=(f"apps/client/f_{i}.py",), labels=("layer:L7",))
    client = _LocalAppClient(app)

    def fake_run(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        return _ok_multi_run(profile, _extract_tids_under_review(prompt), verdict="pass")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_run)

    out: list[Any] = []
    rc = run_acceptance_review_batch(
        project_id="demo",
        args=_make_cli_args(tmp_path, force=True, drain=True, max_batches=5),
        client=client,
        emit=out.append,
    )
    assert rc == 0
    res = out[-1]
    assert res["ok"] is True
    assert res["drained"] is True
    assert res["batches_run"] == 3  # 2 + 2 + 1
    assert len(res["summary"]["settlements"]) == 5
    for i in range(1, 6):
        assert app.tasks.get("demo", f"OPS-{i}").state == "done"


# ---------------------------------------------------------------------------
# 8. Mid-run cancellation (interrupt) preserves checkpoint & resumes cleanly
# ---------------------------------------------------------------------------


def test_mid_run_cancel_preserves_completed_slot_checkpoint_and_resumes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profs = _three_profiles()
    ckpt_store = AcceptanceCheckpointStore(tmp_path / "ckpt", "demo", ttl_sec=3600.0)
    fp = compute_review_snapshot_fingerprint({"commit_sha": "c" * 40, "acceptance_sha256": "ac", "node_ids": []})
    cancel_ev = threading.Event()
    claude_done = threading.Event()
    settled_calls: list[str] = []

    def fake_run_interrupt(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        tids = _extract_tids_under_review(prompt)
        if profile.profile_id == "claude_opus_high":
            claude_done.set()
            return _ok_multi_run(profile, tids, verdict="pass")
        # Wait until claude completes and is checkpointed, then simulate SIGINT interrupting gemini
        claude_done.wait(timeout=2.0)
        time.sleep(0.05)
        cancel_ev.set()
        return {
            "ok": False,
            "cancelled": True,
            "profile": profile.to_dict(),
            "prompt_sha256": "deadbeef",
            "elapsed_s": 0.05,
            "error": "cancelled",
            "payload": None,
        }

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_run_interrupt)
    pkt = {"task_id": "T-int", "title": "Interruptible", "acceptance": ["A"], "owned_paths": ["src/x/a.py"]}

    run_per_task_reviewers_parallel(
        [profs["claude_opus_high"], profs["gemini_neon_high"]],
        project_id="demo",
        task_packets=[pkt],
        workdir=tmp_path,
        on_slot_complete=lambda tid, pid, orig, r: ckpt_store.save_slot(tid, fp, pid, r, origin_profile=orig),
        on_task_complete=lambda tid, _r, _e: settled_calls.append(tid),
        cancel_event=cancel_ev,
    )

    # Task was interrupted mid-flight -> MUST NOT settle yet, and claude's slot MUST be saved!
    assert settled_calls == []
    loaded = ckpt_store.load_task_slots("T-int", fp)
    assert list(loaded.keys()) == ["claude_opus_high"]

    # Now resume with loaded checkpoints -> ONLY gemini runs, claude is NOT re-invoked!
    resumed_calls: list[str] = []

    def fake_run_resume(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        resumed_calls.append(profile.profile_id)
        return _ok_multi_run(profile, _extract_tids_under_review(prompt), verdict="pass")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_run_resume)
    runs2 = run_per_task_reviewers_parallel(
        [profs["claude_opus_high"], profs["gemini_neon_high"]],
        project_id="demo",
        task_packets=[pkt],
        workdir=tmp_path,
        initial_slot_runs={"T-int": loaded},
        on_task_complete=lambda tid, _r, _e: settled_calls.append(tid),
    )
    assert resumed_calls == ["gemini_neon_high"]
    assert settled_calls == ["T-int"]
    assert all(r["ok"] is True for r in runs2)


def test_solo_timeout_fails_over_immediately_without_transient_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profs = _three_profiles()
    attempts: dict[str, int] = {}

    def fake_run(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        tids = _extract_tids_under_review(prompt)
        attempts[profile.profile_id] = attempts.get(profile.profile_id, 0) + 1
        if profile.profile_id == "gemini_neon_high":
            return _err_run(profile, "timeout after 600s")
        return _ok_multi_run(profile, tids, verdict="pass")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_run)

    runs = run_per_task_reviewers_parallel(
        [profs["gemini_neon_high"]],
        project_id="demo",
        task_packets=[{"task_id": "T-timeout", "title": "Solo timeout", "acceptance": ["A"]}],
        workdir=tmp_path,
        available_profiles=profs,
        max_transient_retries=2,
        transient_retry_delay_sec=0.0,
    )

    # Solo timeout must NOT re-burn another full timeout in-slot; it must fail over immediately.
    assert attempts["gemini_neon_high"] == 1
    assert any(pid != "gemini_neon_high" and count == 1 for pid, count in attempts.items())
    assert any(r["ok"] is True for r in runs)
