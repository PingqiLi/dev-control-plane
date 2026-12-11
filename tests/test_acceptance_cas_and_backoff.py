"""Focused tests for PIPE-17: atomic KV-CAS acceptance batch claim/release,
idempotent verdict settlement keyed by (task_id, input_fingerprint, run_id),
and bounded exponential backoff for infra_retryable reviewer failures.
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

from dcp.cli import main
from dcp.cli.acceptance import run_acceptance_review_batch
from dcp.cli.client import _LocalAppClient
from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.core.schema import sha256_json
from dcp.executors.acceptance_reviewer import (
    compute_infra_retry_backoff_seconds,
    evaluate_batch_trigger,
)
from dcp.server import ControlPlaneApp, CoreHttpClient


def _make_spec(project_id: str = "demo", *, extra_acc: dict[str, Any] | None = None) -> ProjectSpec:
    return ProjectSpec(
        project_id=project_id,
        provider="local",
        host="local",
        repository_id=project_id,
        repository_slug=f"local/{project_id}",
        default_branch="main",
        adapter="generic.v1",
        config={
            "review": {"post_land": {
                "batch_size": 1,
                "max_wait_hours": 6.0,
                "max_auto_rejects": 2,
                **(extra_acc or {}),
            }}
        },
    )


def _setup_app(tmp_path: Path, *, extra_acc: dict[str, Any] | None = None) -> ControlPlaneApp:
    db = StateDB(tmp_path / "state.sqlite3")
    app = ControlPlaneApp(db)
    app.projects.register(_make_spec("demo", extra_acc=extra_acc))
    return app


def _add_awaiting_task(
    app: ControlPlaneApp,
    task_id: str,
    *,
    commit_sha: str = "a" * 40,
    title: str | None = None,
    acceptance: tuple[str, ...] = ("AC-1",),
    description: str = "Task spec v1",
) -> None:
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id=task_id,
            title=title or f"Task {task_id}",
            acceptance=acceptance,
            description=description,
        ),
    )
    app.tasks.mark_awaiting_acceptance("demo", task_id, summary={"commit_sha": commit_sha})


def _snapshot_for(app: ControlPlaneApp, task_id: str) -> dict[str, Any]:
    t = app.tasks.get("demo", task_id)
    comp = t.context.get("completion_summary") if isinstance(t.context.get("completion_summary"), dict) else {}
    return {
        "commit_sha": str(comp.get("commit_sha") or ""),
        "description_cas_sha256": t.context.get("description_cas_sha256") or None,
        "issue_body_cas_sha256": t.context.get("issue_body_cas_sha256") or None,
        "acceptance_sha256": sha256_json(list(t.acceptance)),
        "node_ids": [],
    }


def _make_pass_run(task_id: str, *, reviewer_id: str = "claude_opus_high") -> list[dict[str, Any]]:
    return [
        {
            "ok": True,
            "profile": {"id": reviewer_id, "cli": "agy", "model": "claude-opus-5-5-high", "effort": "high"},
            "payload": {
                "results": [
                    {
                        "task_id": task_id,
                        "verdict": "pass",
                        "summary": "Verified end-to-end",
                        "findings": [],
                        "questions": [],
                    }
                ],
                "out_of_scope_proposals": [],
            },
        }
    ]


def _make_grounded_reject_run(task_id: str, *, reviewer_id: str = "claude_opus_high") -> list[dict[str, Any]]:
    return [
        {
            "ok": True,
            "profile": {"id": reviewer_id, "cli": "agy", "model": "claude-opus-5-5-high", "effort": "high"},
            "payload": {
                "results": [
                    {
                        "task_id": task_id,
                        "verdict": "reject",
                        "summary": "Missing real error handling",
                        "findings": [
                            {
                                "severity": "blocker",
                                "confidence": 0.95,
                                "location": "src/app.py:42",
                                "evidence_quote": "pass",
                                "detail": "Silent exception swallow breaks contract",
                            }
                        ],
                        "questions": [],
                    }
                ],
                "out_of_scope_proposals": [],
            },
        }
    ]


def _make_quota_infra_runs() -> list[dict[str, Any]]:
    return [
        {
            "ok": False,
            "profile": {"id": "claude_opus_high", "cli": "agy", "model": "claude-opus-5-5-high", "effort": "high"},
            "error": 'AGY_ERROR {"code":429,"status":"RESOURCE_EXHAUSTED","message":"Individual quota reached"}',
            "payload": None,
        },
        {
            "ok": False,
            "profile": {"id": "gemini_neon_high", "cli": "agy", "model": "gemini-4-neon-high", "effort": "high"},
            "error": "failed to start conversation: empty conversation id",
            "payload": None,
        },
    ]


# ---------------------------------------------------------------------------
# 1. Atomic KV-CAS exclusive claim & release + expired lease reclaim
# ---------------------------------------------------------------------------


def test_acceptance_run_state_atomic_cas_exclusive_claim_and_concurrent_race(tmp_path: Path) -> None:
    app = _setup_app(tmp_path)
    _add_awaiting_task(app, "T-1")

    # 1. Sequential exclusive claim: first succeeds, second gets 409 Conflict
    r1 = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/run-state",
        raw_body=json.dumps({"status": "running", "run_id": "run-1", "task_ids": ["T-1"], "ttl_sec": 600}).encode(),
    )
    assert r1.status == 200
    assert r1.body["ok"] is True
    assert r1.body["claimed"] is True
    assert r1.body["version"] == 1
    assert r1.body["in_progress"]["run_id"] == "run-1"

    r2 = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/run-state",
        raw_body=json.dumps({"status": "running", "run_id": "run-2", "task_ids": ["T-1"], "ttl_sec": 600}).encode(),
    )
    assert r2.status == 409
    assert r2.body["ok"] is False
    assert r2.body["claimed"] is False
    assert r2.body["error"] == "acceptance_batch_already_running"
    assert r2.body["in_progress"]["run_id"] == "run-1"

    # Mismatched idle release does NOT clobber active run-1
    r_bad_idle = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/run-state",
        raw_body=json.dumps({"status": "idle", "run_id": "run-2"}).encode(),
    )
    assert r_bad_idle.status == 200
    assert r_bad_idle.body["ignored"] is True
    assert r_bad_idle.body["released"] is False
    assert r_bad_idle.body["in_progress"]["run_id"] == "run-1"

    # Matching idle release succeeds via CAS and bumps version
    r_idle = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/run-state",
        raw_body=json.dumps({"status": "idle", "run_id": "run-1"}).encode(),
    )
    assert r_idle.status == 200
    assert r_idle.body["released"] is True
    assert r_idle.body["version"] == 2

    # 2. True concurrent race: 6 threads racing to claim simultaneously -> strictly 1 wins, 5 get 409
    n_threads = 6
    barrier = threading.Barrier(n_threads)
    results: list[tuple[str, int, dict[str, Any]]] = []
    lock = threading.Lock()

    def worker(idx: int) -> None:
        rid = f"race-run-{idx}"
        barrier.wait()
        resp = app.dispatch(
            "POST",
            "/v1/projects/demo/acceptance/run-state",
            raw_body=json.dumps({"status": "running", "run_id": rid, "task_ids": ["T-1"], "ttl_sec": 600}).encode(),
        )
        with lock:
            results.append((rid, resp.status, resp.body))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    winners = [r for r in results if r[1] == 200 and r[2].get("claimed") is True]
    losers = [r for r in results if r[1] == 409 and r[2].get("claimed") is False]
    assert len(winners) == 1
    assert len(losers) == n_threads - 1
    winner_rid = winners[0][0]
    kv = app.db.kv_get("demo", "acceptance_review", "in_progress")
    assert kv is not None and kv[1]["run_id"] == winner_rid


def test_acceptance_run_state_expired_lease_reclaim_via_cas(tmp_path: Path) -> None:
    app = _setup_app(tmp_path)
    _add_awaiting_task(app, "T-1")

    # Claim with a started_at far enough in the past that expires_at < now
    past_start = time.time() - 600.0
    r_old = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/run-state",
        raw_body=json.dumps(
            {"status": "running", "run_id": "run-expired", "task_ids": ["T-1"], "started_at": past_start, "ttl_sec": 60}
        ).encode(),
    )
    assert r_old.status == 200
    assert r_old.body["claimed"] is True
    old_ver = r_old.body["version"]

    # New run reclaims the expired lease atomically via CAS
    r_new = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/run-state",
        raw_body=json.dumps(
            {"status": "running", "run_id": "run-fresh", "task_ids": ["T-1"], "ttl_sec": 600}
        ).encode(),
    )
    assert r_new.status == 200
    assert r_new.body["claimed"] is True
    assert r_new.body["version"] == old_ver + 1
    assert r_new.body["in_progress"]["run_id"] == "run-fresh"

    # Delayed idle from expired run does NOT clobber run-fresh
    r_stale_idle = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/run-state",
        raw_body=json.dumps({"status": "idle", "run_id": "run-expired"}).encode(),
    )
    assert r_stale_idle.status == 200
    assert r_stale_idle.body["ignored"] is True
    assert r_stale_idle.body["released"] is False
    kv = app.db.kv_get("demo", "acceptance_review", "in_progress")
    assert kv is not None and kv[1]["status"] == "running" and kv[1]["run_id"] == "run-fresh"


def test_cli_review_batch_dual_cli_race_and_fail_closed_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _setup_app(tmp_path)
    _add_awaiting_task(app, "T-1")
    client = _LocalAppClient(app)

    reviewer_invocations: list[str] = []
    reviewer_lock = threading.Lock()
    claim_barrier = threading.Barrier(2)

    orig_request = client.request

    def synced_request(method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        # Synchronize both CLIs right before their POST run-state claim so both pass batch-status first
        if method == "POST" and path.endswith("/acceptance/run-state") and (payload or {}).get("status") == "running":
            claim_barrier.wait(timeout=5.0)
        return orig_request(method, path, payload)

    def fake_run_reviewers(profiles, *, project_id, task_packets, workdir, **kwargs):
        with reviewer_lock:
            reviewer_invocations.append(f"{project_id}:{[p['task_id'] for p in task_packets]}")
        # Hold briefly so any concurrent racer would overlap if not blocked by CAS
        time.sleep(0.05)
        return _make_pass_run("T-1")

    monkeypatch.setattr("dcp.cli.acceptance.run_per_task_reviewers_parallel", fake_run_reviewers)
    monkeypatch.setattr(client, "request", synced_request)

    def _make_args() -> argparse.Namespace:
        return argparse.Namespace(
            force=True,
            tasks=None,
            max_tasks=None,
            workdir=tmp_path,
            skip_commit_check=True,
            reviewers="claude_opus_high",
            dry_run=False,
            no_auto_award=False,
        )

    emitted_a: list[Any] = []
    emitted_b: list[Any] = []
    rcs: list[int] = []

    def run_cli(out: list[Any]) -> None:
        rc = run_acceptance_review_batch(project_id="demo", args=_make_args(), client=client, emit=out.append)
        rcs.append(rc)

    t_a = threading.Thread(target=run_cli, args=(emitted_a,))
    t_b = threading.Thread(target=run_cli, args=(emitted_b,))
    t_a.start()
    t_b.start()
    t_a.join()
    t_b.join()

    # Strictly ONE CLI invokes paid reviewers; the loser skips cleanly with claimed=False!
    assert len(reviewer_invocations) == 1
    assert rcs == [0, 0]
    all_out = [emitted_a[-1], emitted_b[-1]]
    skipped_outs = [o for o in all_out if isinstance(o, dict) and o.get("skipped") is True]
    settled_outs = [o for o in all_out if isinstance(o, dict) and o.get("ok") is True]
    assert len(skipped_outs) == 1
    assert skipped_outs[0]["claimed"] is False
    assert skipped_outs[0]["error"] == "acceptance_batch_already_running"
    assert len(settled_outs) == 1
    assert app.tasks.get("demo", "T-1").state == "done"

    _add_awaiting_task(app, "T-2")
    paid_calls_after = len(reviewer_invocations)

    class _NetworkFailClaimClient:
        def request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
            if method == "POST" and path.endswith("/acceptance/run-state"):
                raise urllib.error.URLError("connection refused")
            return orig_request(method, path, payload)

    out_net: list[Any] = []
    rc_net = run_acceptance_review_batch(
        project_id="demo", args=_make_args(), client=_NetworkFailClaimClient(), emit=out_net.append
    )
    assert rc_net == 1
    assert out_net[-1]["skipped"] is True
    assert out_net[-1]["claimed"] is False
    assert out_net[-1]["error"] == "connection_error" and out_net[-1]["retryable"]
    assert len(reviewer_invocations) == paid_calls_after


@pytest.mark.parametrize("status,code,expected_rc", [
    (409, "acceptance_batch_already_running", 0),
    (409, "unexpected_conflict", 4),
    (500, "claim_failed", 1),
    (200, "invalid_claim", 1),
])
def test_review_batch_cli_claim_receipt(tmp_path, monkeypatch, capsys, status, code, expected_rc):
    app = _setup_app(tmp_path)
    _add_awaiting_task(app, "T-1")
    local = _LocalAppClient(app)
    monkeypatch.setenv("DCP_ACCEPTANCE_CHECKPOINT_DIR", str(tmp_path / "checkpoints"))

    def request(client, method, path, payload=None):
        if method == "POST" and path.endswith("/acceptance/run-state"):
            body = {"claimed": False, "error": code, "in_progress": {"run_id": "remote-active"}}
            if status == 200:
                return body
            raise urllib.error.HTTPError("https://core.test" + path, status, code, {},
                                         io.BytesIO(json.dumps(body).encode()))
        return local.request(method, path, payload)

    monkeypatch.setattr(CoreHttpClient, "request", request)
    rc = main(["--core-url", "https://core.test", "acceptance", "review-batch", "--project", "demo",
               "--force", "--workdir", str(tmp_path), "--skip-commit-check", "--reviewers", "claude_opus_high"])
    output = capsys.readouterr()
    assert rc == expected_rc
    if rc:
        assert not output.out and json.loads(output.err)["code"] == code
    else:
        assert not output.err
        skipped = json.loads(output.out)
        assert skipped["skipped"] is True and skipped["claimed"] is False
        assert skipped["http_status"] == 409 and skipped["error"] == code
        assert skipped["in_progress"]["run_id"] == "remote-active"


def test_review_batch_drain_reports_failed_claim_after_completed_batch(monkeypatch, capsys):
    outcomes = iter([
        (0, {"summary": {"settlements": {"T-1": {}}}}),
        (1, {"skipped": True, "error": "connection_error", "retryable": True}),
    ])
    monkeypatch.setattr("dcp.cli.acceptance._run_single_acceptance_batch", lambda **_: next(outcomes))
    rc = main(["--core-url", "https://core.test", "acceptance", "review-batch", "--project", "demo", "--drain"])
    output = capsys.readouterr()
    assert rc == 5 and not output.out
    receipt = json.loads(output.err)
    assert receipt["code"] == "connection_error" and "T-1" in receipt["summary"]["settlements"]


# ---------------------------------------------------------------------------
# 2. Idempotent verdict settlement & mismatched run_id rejection
# ---------------------------------------------------------------------------


def test_apply_verdicts_idempotent_dedup_and_mismatched_run_id_409(tmp_path: Path) -> None:
    app = _setup_app(tmp_path)
    _add_awaiting_task(app, "T-pass", commit_sha="1" * 40)
    _add_awaiting_task(app, "T-rej", commit_sha="2" * 40)

    # Claim run-1
    r_claim = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/run-state",
        raw_body=json.dumps({"status": "running", "run_id": "run-1", "task_ids": ["T-pass", "T-rej"]}).encode(),
    )
    assert r_claim.status == 200

    snaps = {
        "T-pass": _snapshot_for(app, "T-pass"),
        "T-rej": _snapshot_for(app, "T-rej"),
    }
    reviewer_runs = [
        {
            "ok": True,
            "profile": {"id": "claude_opus_high", "cli": "agy", "model": "claude-opus-5-5-high", "effort": "high"},
            "payload": {
                "results": [
                    _make_pass_run("T-pass")[0]["payload"]["results"][0],
                    _make_grounded_reject_run("T-rej")[0]["payload"]["results"][0],
                ],
                "out_of_scope_proposals": [],
            },
        }
    ]

    # 1. Mismatched run_id while run-1 is active -> rejected with 409 and ZERO mutations
    r_mismatch = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/apply-verdicts",
        raw_body=json.dumps(
            {
                "run_id": "run-stale-other",
                "task_ids": ["T-pass", "T-rej"],
                "reviewed_snapshots": snaps,
                "reviewer_runs": reviewer_runs,
            }
        ).encode(),
    )
    assert r_mismatch.status == 409
    assert r_mismatch.body["error"] == "stale_or_mismatched_run_id"
    assert r_mismatch.body["active_run_id"] == "run-1"
    assert app.tasks.get("demo", "T-pass").state == "awaiting_acceptance"
    assert app.tasks.get("demo", "T-rej").state == "awaiting_acceptance"
    assert int(app.tasks.get("demo", "T-rej").context.get("review_reject_count", 0)) == 0

    # 2. First legitimate settlement of run-1
    payload_run1 = {
        "run_id": "run-1",
        "task_ids": ["T-pass", "T-rej"],
        "reviewed_snapshots": snaps,
        "reviewer_runs": reviewer_runs,
    }
    r_settle1 = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/apply-verdicts",
        raw_body=json.dumps(payload_run1).encode(),
    )
    assert r_settle1.status == 200
    assert r_settle1.body["deduplicated"] is False
    assert r_settle1.body["summary"]["settlements"]["T-pass"]["action"] == "accepted"
    assert r_settle1.body["summary"]["settlements"]["T-rej"]["action"] == "requeued_for_rework"
    assert r_settle1.body["summary"]["settlements"]["T-rej"]["reject_count"] == 1
    assert app.tasks.get("demo", "T-pass").state == "done"
    assert app.tasks.get("demo", "T-rej").state == "ready"
    assert int(app.tasks.get("demo", "T-rej").context["review_reject_count"]) == 1

    # 3. Duplicate submission of exact same (run_id, task_id, input_fingerprint) -> idempotent deduplicated=True
    r_dup = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/apply-verdicts",
        raw_body=json.dumps(payload_run1).encode(),
    )
    assert r_dup.status == 200
    assert r_dup.body["deduplicated"] is True
    dup_s = r_dup.body["summary"]["settlements"]
    assert dup_s["T-pass"]["action"] == "accepted"
    assert dup_s["T-pass"]["deduplicated"] is True
    assert dup_s["T-rej"]["action"] == "requeued_for_rework"
    assert dup_s["T-rej"]["reject_count"] == 1
    assert dup_s["T-rej"]["deduplicated"] is True
    # Zero duplicate rework increment or state mutation!
    assert app.tasks.get("demo", "T-rej").state == "ready"
    assert int(app.tasks.get("demo", "T-rej").context["review_reject_count"]) == 1

    # 4. Duplicate replay of already-settled run-1 while a newer run-2 is active returns idempotent receipt
    #    and MUST NOT disturb run-2's active in_progress lock!
    _add_awaiting_task(app, "T-other", commit_sha="3" * 40)
    r_claim2 = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/run-state",
        raw_body=json.dumps({"status": "running", "run_id": "run-2", "task_ids": ["T-other"]}).encode(),
    )
    assert r_claim2.status == 200
    r_dup_during_run2 = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/apply-verdicts",
        raw_body=json.dumps(payload_run1).encode(),
    )
    assert r_dup_during_run2.status == 200
    assert r_dup_during_run2.body["deduplicated"] is True
    kv_ip = app.db.kv_get("demo", "acceptance_review", "in_progress")
    assert kv_ip is not None and kv_ip[1]["status"] == "running" and kv_ip[1]["run_id"] == "run-2"

    # Release run-2
    app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/run-state",
        raw_body=json.dumps({"status": "idle", "run_id": "run-2"}).encode(),
    )

    # 5. Reusing old run-1 with a DIFFERENT input_fingerprint is rejected with 409
    bad_snaps = {**snaps, "T-rej": {**snaps["T-rej"], "commit_sha": "9" * 40}}
    r_fp_conflict = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/apply-verdicts",
        raw_body=json.dumps(
            {
                "run_id": "run-1",
                "task_ids": ["T-rej"],
                "reviewed_snapshots": {"T-rej": bad_snaps["T-rej"]},
                "reviewer_runs": _make_grounded_reject_run("T-rej"),
            }
        ).encode(),
    )
    assert r_fp_conflict.status == 409
    assert r_fp_conflict.body["error"] == "stale_or_mismatched_run_id"

    # 6. Genuine 2nd substantive reject under a NEW run_id DOES increment reject_count -> max_auto_rejects escalation
    app.tasks.mark_awaiting_acceptance("demo", "T-rej", summary={"commit_sha": "4" * 40})
    r_claim3 = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/run-state",
        raw_body=json.dumps({"status": "running", "run_id": "run-3", "task_ids": ["T-rej"]}).encode(),
    )
    assert r_claim3.status == 200
    r_settle3 = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/apply-verdicts",
        raw_body=json.dumps(
            {
                "run_id": "run-3",
                "task_ids": ["T-rej"],
                "reviewed_snapshots": {"T-rej": _snapshot_for(app, "T-rej")},
                "reviewer_runs": _make_grounded_reject_run("T-rej"),
            }
        ).encode(),
    )
    assert r_settle3.status == 200
    assert r_settle3.body["summary"]["settlements"]["T-rej"]["action"] == "escalated_max_rejects"
    assert r_settle3.body["summary"]["settlements"]["T-rej"]["reject_count"] == 2
    assert app.tasks.get("demo", "T-rej").state == "escalated"


# ---------------------------------------------------------------------------
# 3. infra_retryable stays in awaiting_acceptance with bounded backoff
# ---------------------------------------------------------------------------


def test_infra_retryable_keeps_awaiting_acceptance_with_bounded_backoff_and_respects_batch_status(
    tmp_path: Path,
) -> None:
    # Backoff schedule unit check: 5m -> 15m -> 30m -> capped at 60m
    assert compute_infra_retry_backoff_seconds(1) == 300
    assert compute_infra_retry_backoff_seconds(2) == 900
    assert compute_infra_retry_backoff_seconds(3) == 1800
    assert compute_infra_retry_backoff_seconds(4) == 3600
    assert compute_infra_retry_backoff_seconds(9) == 3600

    app = _setup_app(tmp_path)
    _add_awaiting_task(app, "T-infra", commit_sha="5" * 40)
    _add_awaiting_task(app, "T-real-human", commit_sha="6" * 40)

    expected_schedule = [300, 900, 1800, 3600, 3600]
    for attempt, expected_sec in enumerate(expected_schedule, start=1):
        rid = f"infra-run-{attempt}"
        r_start = app.dispatch(
            "POST",
            "/v1/projects/demo/acceptance/run-state",
            raw_body=json.dumps({"status": "running", "run_id": rid, "task_ids": ["T-infra"]}).encode(),
        )
        assert r_start.status == 200

        r_apply = app.dispatch(
            "POST",
            "/v1/projects/demo/acceptance/apply-verdicts",
            raw_body=json.dumps(
                {
                    "run_id": rid,
                    "task_ids": ["T-infra"],
                    "reviewed_snapshots": {"T-infra": _snapshot_for(app, "T-infra")},
                    "reviewer_runs": _make_quota_infra_runs(),
                }
            ).encode(),
        )
        assert r_apply.status == 200
        s = r_apply.body["summary"]["settlements"]["T-infra"]
        assert s["action"] == "deferred_infra_retry"
        assert s["infra_retryable"] is True
        assert s["infra_retry_count"] == attempt
        assert s["backoff_sec"] == expected_sec
        assert s["state"] == "awaiting_acceptance"

        # Task MUST remain in awaiting_acceptance, NEVER escalated, failure/reject counts untouched
        t_cur = app.tasks.get("demo", "T-infra")
        assert t_cur.state == "awaiting_acceptance"
        assert t_cur.escalation_reason is None
        assert t_cur.failure_count == 0
        assert int(t_cur.context.get("review_reject_count", 0)) == 0
        backoff = t_cur.context["acceptance_infra_backoff"]
        assert backoff["retry_count"] == attempt
        assert backoff["backoff_sec"] == expected_sec
        next_after = float(backoff["next_review_after"])

        # Duplicate submission of the SAME infra run does NOT advance backoff count
        if attempt == 1:
            r_dup = app.dispatch(
                "POST",
                "/v1/projects/demo/acceptance/apply-verdicts",
                raw_body=json.dumps(
                    {
                        "run_id": rid,
                        "task_ids": ["T-infra"],
                        "reviewed_snapshots": {"T-infra": _snapshot_for(app, "T-infra")},
                        "reviewer_runs": _make_quota_infra_runs(),
                    }
                ).encode(),
            )
            assert r_dup.status == 200
            assert r_dup.body["deduplicated"] is True
            assert app.tasks.get("demo", "T-infra").context["acceptance_infra_backoff"]["retry_count"] == 1

        # batch-status MUST exclude T-infra while backoff is active, then re-admit once elapsed!
        st_during = app._acceptance_status_dict("demo", now=next_after - 10.0)
        assert "T-infra" not in st_during["trigger"]["task_ids"]
        assert "T-infra" in st_during["trigger"]["backoff_task_ids"]
        assert st_during["trigger"]["backoff_count"] == 1
        assert "T-infra" not in st_during["trigger"]["unclassified_task_ids"]

        st_after = app._acceptance_status_dict("demo", now=next_after + 1.0)
        assert "T-infra" in st_after["trigger"]["task_ids"]
        assert "T-infra" not in st_after["trigger"]["backoff_task_ids"]
        assert "T-infra" not in st_after["trigger"]["unclassified_task_ids"]

    # After quota recovers, a genuine PASS clears backoff and completes T-infra
    r_pass_start = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/run-state",
        raw_body=json.dumps({"status": "running", "run_id": "infra-recovered", "task_ids": ["T-infra"]}).encode(),
    )
    assert r_pass_start.status == 200
    r_pass = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/apply-verdicts",
        raw_body=json.dumps(
            {
                "run_id": "infra-recovered",
                "task_ids": ["T-infra"],
                "reviewed_snapshots": {"T-infra": _snapshot_for(app, "T-infra")},
                "reviewer_runs": _make_pass_run("T-infra"),
            }
        ).encode(),
    )
    assert r_pass.status == 200
    assert r_pass.body["summary"]["settlements"]["T-infra"]["action"] == "accepted"
    t_done = app.tasks.get("demo", "T-infra")
    assert t_done.state == "done"
    assert t_done.context.get("acceptance_infra_backoff") is None

    # Pure reviewer parser/CLI failure with zero valid verdicts defers to bounded backoff (no bogus human product card).
    r_parser_crash = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/apply-verdicts",
        raw_body=json.dumps(
            {
                "run_id": "non-retryable-run",
                "task_ids": ["T-real-human"],
                "reviewed_snapshots": {"T-real-human": _snapshot_for(app, "T-real-human")},
                "reviewer_runs": [
                    {
                        "ok": False,
                        "profile": {"id": "claude_opus_high", "cli": "agy", "model": "m", "effort": "high"},
                        "error": "invalid JSON verdict: Expecting value",
                        "payload": None,
                    }
                ],
            }
        ).encode(),
    )
    assert r_parser_crash.status == 200
    assert r_parser_crash.body["summary"]["settlements"]["T-real-human"]["action"] == "deferred_infra_retry"
    assert app.tasks.get("demo", "T-real-human").state == "awaiting_acceptance"

    # Genuine reviewer needs_human with a real product decision question MUST still escalate to human arbitration!
    r_real_human = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/apply-verdicts",
        raw_body=json.dumps(
            {
                "run_id": "real-human-decision-run",
                "task_ids": ["T-real-human"],
                "reviewed_snapshots": {"T-real-human": _snapshot_for(app, "T-real-human")},
                "reviewer_runs": [
                    {
                        "ok": True,
                        "profile": {"id": "claude_opus_high", "cli": "agy", "model": "m", "effort": "high"},
                        "error": None,
                        "payload": {
                            "results": [
                                {
                                    "task_id": "T-real-human",
                                    "verdict": "needs_human",
                                    "summary": "Product trade-off requires operator choice",
                                    "findings": [],
                                    "questions": [
                                        {
                                            "id": "q1",
                                            "question": "Choose fallback behavior?",
                                            "options": [
                                                {"id": "a", "label": "Fail closed"},
                                                {"id": "b", "label": "Warn only"},
                                            ],
                                        }
                                    ],
                                }
                            ],
                            "out_of_scope_proposals": [],
                        },
                    }
                ],
            }
        ).encode(),
    )
    assert r_real_human.status == 200
    assert r_real_human.body["summary"]["settlements"]["T-real-human"]["action"] == "escalated_needs_human"
    assert app.tasks.get("demo", "T-real-human").state == "escalated"


def test_evaluate_batch_trigger_backoff_lifts_immediately_when_task_spec_changes() -> None:
    now = 1_750_000_000.0
    task_dict = {
        "task_id": "T-chg",
        "acceptance": ["AC-v1"],
        "updated_at": now - 600.0,
        "context": {
            "completion_summary": {"commit_sha": "a" * 40, "landed_at": now - 600.0},
            "acceptance_infra_backoff": {
                "retry_count": 2,
                "backoff_sec": 900,
                "next_review_after": now + 800.0,
                "review_fingerprint": "old-fingerprint-that-no-longer-matches",
            },
            "last_acceptance_review": {
                "verdict": "needs_human",
                "infra_retryable": True,
                "review_fingerprint": "old-fingerprint-that-no-longer-matches",
            },
        },
    }
    trig = evaluate_batch_trigger([task_dict], batch_size=1, now=now)
    assert trig["task_ids"] == ["T-chg"]
    assert trig["backoff_task_ids"] == []
    assert trig["should_trigger"] is True


def test_deterministic_cas_conflict_on_running_and_idle_never_clobbers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _setup_app(tmp_path)
    _add_awaiting_task(app, "T-1")

    # Simulate a concurrent racer inserting version 1 right after kv_get inside status='running'
    orig_kv_cas_put = app.db.kv_cas_put
    orig_get = app.db.kv_get
    raced_once = {"done": False}

    def racing_get(project_id, namespace, key):
        observed = orig_get(project_id, namespace, key)
        if namespace == "acceptance_review" and key == "in_progress" and not raced_once["done"]:
            raced_once["done"] = True
            # Another worker wins the slot first (advancing version 0 -> 1)
            orig_kv_cas_put(
                project_id,
                namespace,
                key,
                {
                    "status": "running",
                    "run_id": "racer-winner",
                    "task_ids": ["T-1"],
                    "started_at": time.time(),
                    "expires_at": time.time() + 600.0,
                },
                expected_version=0,
            )
        return observed

    monkeypatch.setattr(app.db, "kv_get", racing_get)
    r_lost = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/run-state",
        raw_body=json.dumps({"status": "running", "run_id": "racer-loser", "task_ids": ["T-1"]}).encode(),
    )
    assert r_lost.status == 409
    assert r_lost.body["claimed"] is False
    assert r_lost.body["in_progress"]["run_id"] == "racer-winner"

    # Now simulate a concurrent reclaim between kv_get and kv_cas_put during status='idle'
    monkeypatch.setattr(app.db, "kv_get", orig_get)
    raced_idle = {"done": False}

    def racing_idle_put(project_id, namespace, key, value, *, expected_version=None, now=None):
        if namespace == "acceptance_review" and key == "in_progress" and not raced_idle["done"]:
            raced_idle["done"] = True
            orig_kv_cas_put(
                project_id,
                namespace,
                key,
                {
                    "status": "running",
                    "run_id": "newer-run",
                    "task_ids": ["T-1"],
                    "started_at": time.time(),
                    "expires_at": time.time() + 600.0,
                },
                expected_version=expected_version,
                now=now,
            )
        return orig_kv_cas_put(project_id, namespace, key, value, expected_version=expected_version, now=now)

    monkeypatch.setattr(app.db, "kv_cas_put", racing_idle_put)
    r_idle_race = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/run-state",
        raw_body=json.dumps({"status": "idle", "run_id": "racer-winner"}).encode(),
    )
    assert r_idle_race.status == 200
    assert r_idle_race.body["ignored"] is True
    assert r_idle_race.body["released"] is False
    assert r_idle_race.body["in_progress"]["run_id"] == "newer-run"
    kv = app.db.kv_get("demo", "acceptance_review", "in_progress")
    assert kv is not None and kv[1]["status"] == "running" and kv[1]["run_id"] == "newer-run"


def test_apply_verdicts_idempotent_replay_without_caller_snapshots(tmp_path: Path) -> None:
    app = _setup_app(tmp_path)
    _add_awaiting_task(app, "T-no-snap", commit_sha="7" * 40)

    r_start = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/run-state",
        raw_body=json.dumps({"status": "running", "run_id": "run-nosnap", "task_ids": ["T-no-snap"]}).encode(),
    )
    assert r_start.status == 200

    body_bytes = json.dumps(
        {
            "run_id": "run-nosnap",
            "task_ids": ["T-no-snap"],
            "reviewer_runs": _make_pass_run("T-no-snap"),
        }
    ).encode()
    r1 = app.dispatch("POST", "/v1/projects/demo/acceptance/apply-verdicts", raw_body=body_bytes)
    assert r1.status == 200
    assert r1.body["deduplicated"] is False
    assert r1.body["summary"]["settlements"]["T-no-snap"]["action"] == "accepted"
    assert app.tasks.get("demo", "T-no-snap").state == "done"

    r2 = app.dispatch("POST", "/v1/projects/demo/acceptance/apply-verdicts", raw_body=body_bytes)
    assert r2.status == 200
    assert r2.body["deduplicated"] is True
    assert r2.body["summary"]["settlements"]["T-no-snap"]["action"] == "accepted"
    assert r2.body["summary"]["settlements"]["T-no-snap"]["deduplicated"] is True



@pytest.mark.parametrize("verdict", ["pass", "reject"])
def test_long_contract_bytes_reach_reviewer_and_settle(tmp_path, monkeypatch, verdict):
    app = _setup_app(tmp_path)
    description = "  开头\n" + "长期规格甲" * 1800 + "\n结尾：保留  \n"
    issue_body = "  原始议题\n" + "独立要求乙" * 1800 + "\n另一结尾\n"
    _add_awaiting_task(app, "T-long", description=description)
    app.tasks.bind_github_issue(
        "demo", "T-long", issue_number=81, issue_url="https://example.test/81",
        issue_body=issue_body,
    )
    received = []

    def review(profile, *, prompt, workdir):
        received.append(prompt)
        assert description in prompt
        assert issue_body not in prompt
        reply = _make_pass_run if verdict == "pass" else _make_grounded_reject_run
        return reply("T-long", reviewer_id=profile.profile_id)[0]

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", review)
    args = argparse.Namespace(force=True, tasks="T-long", max_tasks=1, workdir=tmp_path,
                              skip_commit_check=True, reviewers="claude_opus_high",
                              dry_run=False, no_auto_award=True)
    outputs = []
    rc = run_acceptance_review_batch(
        project_id="demo", args=args, client=_LocalAppClient(app), emit=outputs.append,
    )
    assert rc == 0 and received
    settlement = outputs[-1]["summary"]["settlements"]["T-long"]
    assert settlement["action"] == ("accepted" if verdict == "pass" else "requeued_for_rework")


@pytest.mark.parametrize("failure", ["excerpt", "tampered", "missing", "failed_detail", "truncated_ac", "changed_after_review"])
def test_unverified_or_changed_contract_cannot_settle(tmp_path, monkeypatch, failure):
    app = _setup_app(tmp_path)
    original = "审查这个版本\n" * 1800 + "END-OF-ORIGINAL"
    _add_awaiting_task(app, "T-guard", description=original)
    client = _LocalAppClient(app)
    request = client.request

    def altered(method, path, payload=None):
        if method == "GET" and path.endswith("/tasks/T-guard") and failure == "failed_detail":
            raise OSError("detail unavailable")
        answer = request(method, path, payload)
        if method == "GET" and path.endswith("/tasks/T-guard"):
            if failure == "truncated_ac":
                answer["task"]["acceptance"] = []
            if failure == "excerpt":
                answer["description"] = original[:8192]
                answer["description_status"] = "truncated"
            elif failure == "tampered":
                answer["description"] = original.replace("END", "BAD")
            elif failure == "missing":
                answer["description"] = None
                answer["description_status"] = "missing_cas"
        return answer

    def review(profile, *, prompt, workdir):
        assert failure not in {"failed_detail", "truncated_ac"}, "model started without authoritative task detail"
        if failure == "changed_after_review":
            assert original in prompt
            app.tasks.update_task("demo", "T-guard", description=original + " new revision")
        else:
            assert original not in prompt
            assert "CAS snapshot is missing/unavailable" in prompt
        return _make_pass_run("T-guard", reviewer_id=profile.profile_id)[0]

    monkeypatch.setattr(client, "request", altered)
    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", review)
    args = argparse.Namespace(force=True, tasks="T-guard", max_tasks=1, workdir=tmp_path,
                              skip_commit_check=True, reviewers="claude_opus_high",
                              dry_run=False, no_auto_award=True)
    outputs = []
    rc = run_acceptance_review_batch(project_id="demo", args=args, client=client, emit=outputs.append)
    if failure in {"failed_detail", "truncated_ac"}:
        assert rc == 1 and outputs[-1]["error"] == "incomplete_acceptance_contract"
    else:
        assert rc == 0
        assert outputs[-1]["summary"]["settlements"]["T-guard"]["action"] == "stale_review_requeue_needed"
    assert app.tasks.get("demo", "T-guard").state == "awaiting_acceptance"


def test_compact_sibling_is_not_the_contract_for_its_solo_review():
    from dcp.executors.acceptance_reviewer import build_batch_acceptance_prompt

    description = "C" * 9000 + " shared footer"
    issue_body = description + " with a different mirrored footer"
    target = {"task_id": "T", "depends_on": ["S"]}
    sibling = {"task_id": "S", "description": description, "issue_body": issue_body}
    # A related sibling is a compact overview; if promoted to the solo/fallback
    # target it must acquire both full bodies even if supplied labels coincide.
    sibling["description_cas_sha256"] = sibling["issue_body_cas_sha256"] = "f" * 64
    compact = build_batch_acceptance_prompt("demo", [target], batch_context_packets=[target, sibling])
    assert description not in compact
    solo = build_batch_acceptance_prompt("demo", [sibling], batch_context_packets=[target, sibling])
    assert description in solo and issue_body not in solo
    legacy_only = {"task_id": "S", "description": "", "issue_body": issue_body}
    solo_legacy = build_batch_acceptance_prompt("demo", [legacy_only], batch_context_packets=[target, legacy_only])
    assert issue_body in solo_legacy


@pytest.mark.parametrize("review_fails", [False, True])
def test_local_review_renews_short_lease_until_review_exits(tmp_path, monkeypatch, review_fails):
    ttl = 2
    app = _setup_app(tmp_path, extra_acc={"run_lease_ttl_sec": ttl})
    _add_awaiting_task(app, "T-long")
    client = _LocalAppClient(app)
    rival = ControlPlaneApp(StateDB(app.db.path))
    path = "/v1/projects/demo/acceptance/run-state"
    renewed_past_expiry = threading.Event()
    renewals = []
    claim = {}
    request = client.request

    def observe(method, url, payload=None):
        response = request(method, url, payload)
        if url == path and payload["status"] == "running":
            run = response["run"]
            if payload.get("heartbeat"):
                renewals.append(threading.current_thread())
                if run["updated_at"] > claim["expires_at"]:
                    renewed_past_expiry.set()
            else:
                claim.update(run)
        return response

    def slow_review(*args, **kwargs):
        assert claim["expires_at"] - claim["started_at"] == pytest.approx(ttl)
        assert renewed_past_expiry.wait(timeout=ttl * 3)
        assert len(renewals) >= 2
        for payload, error in [
            ({"run_id": "competitor"}, "acceptance_batch_already_running"),
            ({"run_id": claim["run_id"], "runner": "other", "heartbeat": True}, "acceptance_lease_mismatch"),
        ]:
            res = rival.dispatch("POST", path, raw_body=json.dumps({
                "status": "running", "task_ids": ["T-long"], **payload,
            }).encode())
            assert res.status == 409 and res.body["error"] == error
        if review_fails:
            raise RuntimeError("model failed")
        return _make_pass_run("T-long")

    monkeypatch.setattr(client, "request", observe)
    monkeypatch.setattr("dcp.cli.acceptance.run_per_task_reviewers_parallel", slow_review)
    args = argparse.Namespace(force=True, tasks=None, max_tasks=None, workdir=tmp_path,
                              skip_commit_check=True, reviewers="claude_opus_high", dry_run=False, no_auto_award=True)
    if review_fails:
        with pytest.raises(RuntimeError, match="model failed"):
            run_acceptance_review_batch(project_id="demo", args=args, client=client, emit=lambda _: None)
    else:
        assert run_acceptance_review_batch(project_id="demo", args=args, client=client, emit=lambda _: None) == 0
        assert app.tasks.get("demo", "T-long").state == "done"
    assert all(not thread.is_alive() for thread in renewals)
    assert rival.db.kv_get("demo", "acceptance_review", "in_progress")[1]["status"] == "idle"

@pytest.mark.parametrize(("required", "exploratory"), [(25, 0), (26, 0), (0, 26), (51, 52)])
def test_full_acceptance_contract_settles_on_first_pass(tmp_path, monkeypatch, required, exploratory):
    app = _setup_app(tmp_path)
    ac = [f"required criterion [{i}]" for i in range(required)]
    exp = [f"exploratory criterion [{i}]" for i in range(exploratory)]
    app.tasks.add_task("demo", TaskSpec(task_id="T-many", title="Long contract", acceptance=tuple(ac),
                                        exploratory_acceptance=tuple(exp)))
    app.tasks.mark_awaiting_acceptance("demo", "T-many", summary={"commit_sha": "a" * 40})
    client = _LocalAppClient(app)
    request = client.request

    def clipped_context(method, path, payload=None):
        result = request(method, path, payload)
        if method == "GET" and path.endswith("/context"):
            result["context"]["acceptance_criteria"] = ac[:6]
        return result

    prompts = []

    def review(profile, *, prompt, workdir):
        prompts.append(prompt)
        return _make_pass_run("T-many", reviewer_id=profile.profile_id)[0]

    monkeypatch.setattr(client, "request", clipped_context)
    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", review)
    args = argparse.Namespace(force=True, tasks="T-many", max_tasks=1, workdir=tmp_path, skip_commit_check=True,
                              reviewers="claude_opus_high", dry_run=False, no_auto_award=True)
    outputs = []
    assert run_acceptance_review_batch(project_id="demo", args=args, client=client, emit=outputs.append) == 0
    assert len(prompts) == 1 and all(item in prompts[0] for item in ac + exp)
    assert outputs[-1]["summary"]["settlements"]["T-many"]["action"] == "accepted"
    assert app.tasks.get("demo", "T-many").state == "done"


def test_post_land_api_profile_settles_using_project_metadata(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from urllib import request

    app = _setup_app(tmp_path)
    spec = app.projects.get("demo").spec
    spec.config["harnesses"] = {"http_llm": {"aliases": ["team-api"], "family": "team-family"}}
    spec.config["review"]["post_land"].update(auto_route_by_author=False, default_reviewers=["team"],
        reviewers={"team": {"harness": "team-api", "model": "team-model"}})
    app.projects.update_config(spec)
    _add_awaiting_task(app, "T-api", acceptance=("Check the documented contract",))
    calls = []

    def respond(req, *, timeout):
        data = json.loads(req.data)
        assert data["response_format"]["json_schema"]["strict"]
        assert "Check the documented contract" in data["messages"][0]["content"]
        calls.append(data["model"])
        verdict = {"results": [{"task_id": "T-api", "verdict": "pass", "summary": "checked", "findings": [],
                                "questions": [], "locked_finding_statuses": []}], "out_of_scope_proposals": []}
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(verdict)}}]}).encode())

    monkeypatch.setattr(request, "build_opener", lambda *_: SimpleNamespace(open=respond))
    args = argparse.Namespace(force=True, tasks="T-api", max_tasks=1, workdir=tmp_path, skip_commit_check=True,
                              reviewers=None, dry_run=False, no_auto_award=True)
    outputs = []
    assert run_acceptance_review_batch(project_id="demo", args=args, client=_LocalAppClient(app),
                                       emit=outputs.append) == 0
    assert calls == ["team-model"] and outputs[-1]["summary"]["settlements"]["T-api"]["action"] == "accepted"


def test_batch_cli_resolves_profiles_on_execution_host(tmp_path, monkeypatch):
    local = tmp_path / "hosts.toml"
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(local))
    local.write_text('[reviewers.claude_opus_high]\ncli="codex"\nmodel="core-model"\n')
    app = _setup_app(tmp_path, extra_acc={"reviewers": {"audit": {"cli": "codex", "model": "project-model"}}})
    _add_awaiting_task(app, "T")
    client = _LocalAppClient(app)
    request = client.request
    status = request("GET", "/v1/projects/demo/acceptance/batch-status")
    monkeypatch.setattr(client, "request", lambda method, path, *args: status if path.endswith("/batch-status")
                        else request(method, path, *args))
    local.write_text('[reviewers.claude_opus_high]\ncli="codex"\nmodel="worker-model"\n'
                     '[reviewers.audit]\ncli="codex"\nmodel="worker-audit"\n'
                     '[reviewers.worker_only]\ncli="codex"\nmodel="worker-only"\n')
    selected = {}

    def review(profiles, **kwargs):
        selected.update({p.profile_id: p.model for p in profiles})
        return _make_pass_run("T")

    monkeypatch.setattr("dcp.cli.acceptance.run_per_task_reviewers_parallel", review)
    args = argparse.Namespace(force=True, tasks="T", max_tasks=1, workdir=tmp_path, skip_commit_check=True,
                              reviewers="claude_opus_high,audit,worker_only", dry_run=True)
    assert run_acceptance_review_batch(project_id="demo", args=args, client=client, emit=lambda _: None) == 0
    assert selected == {"claude_opus_high": "worker-model", "audit": "project-model", "worker_only": "worker-only"}
