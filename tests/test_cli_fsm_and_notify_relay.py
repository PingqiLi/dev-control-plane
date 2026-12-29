"""End-to-end tests for CLI FSM commands, external pull relay, and Worker/Deliver/Acceptance notify wiring."""

from __future__ import annotations

import json
from pathlib import Path
import time
from typing import Any

import pytest

from dcp.cli.main import main as cli_main
from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.server import ControlPlaneApp, CoreHttpClient, WorkerPool


def _run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, Any]:
    rc = cli_main(argv)
    captured = capsys.readouterr()
    out = (captured.err if rc else captured.out).strip()
    return rc, (json.loads(out) if out else None)


def _seed_project(
    db_path: Path,
    *,
    project_id: str = "demo",
    notify_cfg: dict[str, Any] | None = None,
    extra_config: dict[str, Any] | None = None,
) -> ControlPlaneApp:
    cfg: dict[str, Any] = dict(extra_config or {})
    if notify_cfg is not None:
        cfg["operator_notify"] = notify_cfg
    app = ControlPlaneApp(StateDB(db_path))
    app.projects.register(
        ProjectSpec(
            project_id=project_id,
            provider="local",
            host="local",
            repository_id=project_id,
            repository_slug=f"local/{project_id}",
            default_branch="main",
            adapter="generic.v1",
            config=cfg,
        )
    )
    return app


def test_cli_task_fsm_subcommands_end_to_end(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
):
    for env_key in ("CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID", "DCP_THREAD_ID", "DCP_HARNESS"):
        monkeypatch.delenv(env_key, raising=False)
    db_path = tmp_path / "state.sqlite3"
    _seed_project(db_path, notify_cfg={"enabled": True, "transport": "pull_relay", "cooldown_seconds": 0})
    base = ["--db", str(db_path)]

    # 1. `dcp task add --blocked-reason ... --block-kind parked`
    rc, parked = _run_cli(
        base + [
            "task", "add", "--project", "demo", "--title", "Long-term refactor",
            "--blocked-reason", "Deferred until next quarter", "--block-kind", "parked",
        ],
        capsys,
    )
    assert rc == 0
    assert parked["task"]["state"] == "blocked"
    assert parked["task"]["context"]["block_kind"] == "parked"

    # 2. `dcp task add` + `dcp task block --kind external_wait`
    rc, active = _run_cli(
        base + ["task", "add", "--project", "demo", "--title", "Needs maintenance window"],
        capsys,
    )
    assert rc == 0
    tid = active["task"]["task_id"]

    rc, blocked = _run_cli(
        base + [
            "task", "block", "--project", "demo", "--id", tid,
            "--kind", "external_wait", "--reason", "Waiting for freeze window",
        ],
        capsys,
    )
    assert rc == 0
    assert blocked["task"]["state"] == "blocked"
    assert blocked["task"]["context"]["block_kind"] == "external_wait"
    assert isinstance(blocked["task"]["context"].get("blocked_since"), (int, float))

    # 3. `dcp task escalate` with --question and short --option syntax
    rc, esc = _run_cli(
        base + [
            "task", "escalate", "--project", "demo", "--id", tid,
            "--reason", "Need authorization to use isolated clone",
            "--question", "Authorize isolated engineering clone?",
            "--option", "*Approve & unblock::approve_and_unblock::Run against isolated clone",
            "--option", "Cancel::cancel_task::Abort this benchmark run",
        ],
        capsys,
    )
    assert rc == 0
    assert esc["task"]["state"] == "escalated"
    assert esc["task"]["context"]["escalation_kind"] == "human_decision"
    qs = esc["task"]["context"]["decision_questions"]
    assert len(qs) == 1
    assert qs[0]["options"][0]["action"] == "approve_and_unblock"
    assert qs[0]["options"][0]["recommended"] is True
    assert qs[0]["options"][1]["action"] == "cancel_task"

    # Operator notification should be queued for escalation
    rc, listed = _run_cli(base + ["notify", "list", "--project", "demo", "--task", tid], capsys)
    assert rc == 0
    assert len(listed["notifications"]) == 1
    assert listed["notifications"][0]["state"] == "pending"

    # 4. `dcp task decision --action approve_and_unblock` unblocks & suppresses pending notification
    rc, dec = _run_cli(
        base + [
            "task", "decision", "--project", "demo", "--id", tid,
            "--action", "approve_and_unblock", "--note", "Authorized isolated clone",
        ],
        capsys,
    )
    assert rc == 0
    assert dec["task"]["state"] == "ready"

    rc, listed_after = _run_cli(base + ["notify", "list", "--project", "demo", "--task", tid], capsys)
    assert rc == 0
    assert listed_after["notifications"][0]["state"] == "suppressed"

    # 5. `dcp task escalate --questions-json` + `dcp task decision --action cancel_task`
    q_json = json.dumps([{"question": "Cancel?", "options": [{"label": "Cancel", "action": "cancel_task"}]}])
    rc, esc2 = _run_cli(
        base + [
            "task", "escalate", "--project", "demo", "--id", tid,
            "--reason", "Superseded by new plan", "--questions-json", q_json,
        ],
        capsys,
    )
    assert rc == 0
    assert esc2["task"]["state"] == "escalated"

    rc, dec2 = _run_cli(
        base + ["task", "decision", "--project", "demo", "--id", tid, "--action", "cancel_task", "--note", "Superseded"],
        capsys,
    )
    assert rc == 0
    assert dec2["task"]["state"] == "cancelled"

    # 6. `dcp task evidence-wait` & `dcp task rebuttal`
    app = ControlPlaneApp(StateDB(db_path))
    landed_sha = "a" * 40
    t2 = app.tasks.add_task("demo", TaskSpec(task_id="T-90", title="Runtime verification task"))
    app.tasks.mark_awaiting_acceptance("demo", t2.task_id, summary={"commit_sha": landed_sha})

    rc, ew = _run_cli(
        base + [
            "task", "evidence-wait", "--project", "demo", "--id", "T-90",
            "--reason", "Awaiting 24h stability soak receipt",
            "--commit", landed_sha,
            "--evidence-ref", "run://soak-1,log://soak-1",
        ],
        capsys,
    )
    assert rc == 0
    assert ew["task"]["context"]["evidence_wait"]["reason"] == "Awaiting 24h stability soak receipt"
    assert ew["task"]["context"]["evidence_wait"]["evidence_refs"] == ["run://soak-1", "log://soak-1"]

    rc, reb = _run_cli(
        base + [
            "task", "rebuttal", "--project", "demo", "--id", "T-90",
            "--finding-id", "F-42", "--commit", landed_sha,
            "--evidence", "Covered by integration test line 88", "--summary", "Verified safe",
        ],
        capsys,
    )
    assert rc == 0
    rebs = reb["task"]["context"]["rework_rebuttals"]
    assert len(rebs) == 1
    assert rebs[0]["finding_id"] == "F-42"
    assert rebs[0]["commit_sha"] == landed_sha

    # 7. `dcp project update --operator-notify-json`
    rc, updated_proj = _run_cli(
        base + [
            "project", "update", "--project", "demo",
            "--operator-notify-json", json.dumps({"enabled": True, "transport": "pull_relay", "max_per_24h": 24}),
        ],
        capsys,
    )
    assert rc == 0
    assert updated_proj["config"]["operator_notify"]["max_per_24h"] == 24


def test_worker_deliver_and_acceptance_notification_wiring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    db_path = tmp_path / "state.sqlite3"
    app = _seed_project(
        db_path,
        notify_cfg={
            "enabled": True,
            "transport": "pull_relay",
            "cooldown_seconds": 0,
        },
        extra_config={
            "review": {"post_land": {
                "review_scope": "all",
                "max_rejects": 1,
                "auto_split_on_non_blocking_max_rejects": False,
                "manual_acceptance_tasks": ["T-SIGN"],
            }},
        },
    )
    spec = app.projects.get("demo").spec

    # 1. Worker maintenance recovers expired delivering notification leases
    n_exp = app.notifications.enqueue(
        spec, event_kind="test", dedupe_key="lease-exp", headline="Lease expire check", payload={}, force=True, now=100.0
    )["notification"]
    n_exp_id = n_exp["notification_id"]
    claimed_exp = app.notifications.claim_batch(claimed_by="crashed-worker", project_ids={"demo"}, lease_seconds=10.0, now=100.0)
    assert len(claimed_exp) == 1 and claimed_exp[0]["notification_id"] == n_exp_id
    # Put one with external_id and expired lease -> should become `uncertain` and then reconcile!
    with app.db.write() as conn:
        conn.execute(
            "UPDATE operator_notifications SET external_id = 'msg-direct-exp', lease_until = 1.0 WHERE notification_id = ?",
            (n_exp_id,),
        )

    # WorkerPool operation finishing `uncertain` enqueues `uncertain_operation`
    app.ops.submit(
        project_id="demo",
        operation_id="deliver:task:T-UNC:abc",
        aggregate_key="task:T-UNC",
        kind="deliver",
        payload={"task_id": "T-UNC", "commit_sha": "b" * 40},
        authority={"principal": "test"},
    )
    pool = WorkerPool(
        app,
        concurrency=1,
        operation_handler=lambda _a, _op, _ev: ("uncertain", {"settlement_status": "merged_pending_settlement"}, "merge_unknown"),
    )
    # First tick: run_once executes op (uncertain -> enqueues) and runs maintenance (recovers lease)
    pool.run_once(run_maintenance=True)
    assert app.notifications.get(n_exp_id)["state"] == "uncertain"

    unc_notifs = [
        n for n in app.notifications.list_notifications(project_id="demo")
        if n["event_kind"] == "uncertain_operation"
    ]
    assert len(unc_notifs) == 1
    assert unc_notifs[0]["payload"]["operation_id"] == "deliver:task:T-UNC:abc"

    # 2. Deliver resolve suppresses still-pending `uncertain_operation` notification
    app2 = _seed_project(
        tmp_path / "state2.sqlite3",
        notify_cfg={"enabled": True, "transport": "pull_relay", "cooldown_seconds": 0},
        extra_config={
            "review": {"post_land": {
                "review_scope": "all",
                "max_rejects": 1,
                "auto_split_on_non_blocking_max_rejects": False,
                "manual_acceptance_tasks": ["T-SIGN"],
            }},
        },
    )
    app2.ops.submit(
        project_id="demo",
        operation_id="op-unc-resolve",
        aggregate_key="task:T-R",
        kind="verify",
        payload={"task_id": "T-R", "commit_sha": "c" * 40},
        authority={"principal": "test"},
    )
    claimed_op = app2.ops.claim_next(worker_id="runner-1", lease_seconds=60.0)
    assert claimed_op is not None
    rep_resp = app2.dispatch(
        "POST",
        "/v1/runners/report",
        raw_body=json.dumps({
            "project_id": "demo",
            "operation_id": claimed_op.operation_id,
            "claim_token": claimed_op.claim_token,
            "outcome": "uncertain",
            "error": "runner_lost_connection",
        }).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    assert rep_resp.status == 200
    pending_unc = [
        n for n in app2.notifications.list_notifications(project_id="demo")
        if n["event_kind"] == "uncertain_operation"
    ]
    assert len(pending_unc) == 1
    assert pending_unc[0]["state"] == "pending"

    cur_op = app2.ops.get("demo", "op-unc-resolve")
    res_resp = app2.dispatch(
        "POST",
        f"/v1/projects/demo/operations/{cur_op.operation_id}/resolve",
        raw_body=json.dumps({"expected_version": cur_op.version, "outcome": "failed", "evidence": {"ok": True}}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    assert res_resp.status == 200
    assert app2.notifications.get(pending_unc[0]["notification_id"])["state"] == "suppressed"

    # 3. Acceptance apply-verdicts: human_signoff & rework_arbitration enqueue notifications; accepted suppresses
    head = "d" * 40
    app2.tasks.add_task("demo", TaskSpec(task_id="T-SIGN", title="Manual signoff task"))
    app2.tasks.mark_awaiting_acceptance("demo", "T-SIGN", summary={"commit_sha": head})

    app2.tasks.add_task("demo", TaskSpec(task_id="T-ARB", title="Rework arbitration task"))
    app2.tasks.mark_awaiting_acceptance("demo", "T-ARB", summary={"commit_sha": head})
    app2.tasks.update_task_context(
        "demo",
        "T-ARB",
        {
            "review_reject_count": 2,
            "locked_rework_findings": [
                {"finding_id": "B-1", "severity": "blocker", "location": "src/a.py:10", "detail": "Race condition"}
            ],
            "locked_rework_version": 1,
        },
    )

    app2.tasks.add_task("demo", TaskSpec(task_id="T-PASS", title="Normal accepted task"))
    app2.tasks.mark_awaiting_acceptance("demo", "T-PASS", summary={"commit_sha": head})
    app2.notifications.enqueue(
        app2.projects.get("demo").spec,
        event_kind="task_escalated",
        dedupe_key="prior-T-PASS",
        headline="Prior alert on T-PASS",
        payload={"task_id": "T-PASS"},
        task_id="T-PASS",
        force=True,
    )

    verdict_body = {
        "merged": {
            "reviewers": [{"id": "r1", "ok": True, "model": "m1", "effort": "high"}],
            "results": {
                "T-SIGN": {"verdict": "pass", "summaries": ["Looks great"], "findings": []},
                "T-ARB": {
                    "verdict": "reject",
                    "summaries": ["Blocker found"],
                    "findings": [
                        {
                            "finding_id": "B-1",
                            "severity": "blocker",
                            "confidence": 0.95,
                            "location": "src/a.py:10",
                            "detail": "Race condition",
                        }
                    ],
                },
                "T-PASS": {"verdict": "pass", "summaries": ["All good"], "findings": []},
            },
        }
    }
    v_resp = app2.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/apply-verdicts",
        raw_body=json.dumps(verdict_body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    assert v_resp.status == 200
    settlements = v_resp.body["summary"]["settlements"]
    assert settlements["T-SIGN"]["action"] == "awaiting_human_signoff"
    assert settlements["T-ARB"]["action"] == "escalated_max_rejects"
    assert settlements["T-PASS"]["action"] == "accepted"

    sign_notifs = app2.notifications.list_notifications(project_id="demo", task_id="T-SIGN")
    assert len(sign_notifs) == 1
    assert sign_notifs[0]["state"] == "pending"
    assert sign_notifs[0]["payload"]["escalation_kind"] == "human_signoff"

    arb_notifs = app2.notifications.list_notifications(project_id="demo", task_id="T-ARB")
    assert len(arb_notifs) == 1
    assert arb_notifs[0]["state"] == "pending"
    assert arb_notifs[0]["payload"]["escalation_kind"] == "rework_arbitration"

    pass_notifs = app2.notifications.list_notifications(project_id="demo", task_id="T-PASS")
    assert len(pass_notifs) == 1
    assert pass_notifs[0]["state"] == "suppressed"


@pytest.mark.parametrize("missing_receipt", [False, True])
def test_local_recover_resolve_settles_verified_delivery(tmp_path, capsys, missing_receipt):
    from test_land_fencing import _git, _land_with_pending_settlement, _notification_states, _replace_pending_receipt

    app, bare, op = _land_with_pending_settlement(tmp_path)
    if missing_receipt:
        _replace_pending_receipt(app, op, None)
    initial_task = app.tasks.get("demo", "T-4")
    rc, result = _run_cli([
        "--db", str(app.db.path), "recover", "resolve", "--project", "demo", "--operation", op.operation_id,
        "--version", str(op.version), "--outcome", "succeeded",
        "--evidence", json.dumps({"target_state": "done", "summary": {"verified": True}}),
    ], capsys)
    assert _git(bare, "rev-parse", "main") == op.result["merged_commit_sha"]
    task = app.tasks.get("demo", "T-4")
    notification = _notification_states(app)[f"uncertain_operation:{op.operation_id}"]
    if missing_receipt:
        assert rc == 4 and "merged_pending_settlement" in result["message"]
        assert app.ops.get("demo", op.operation_id) == op
        assert task == initial_task
        assert app.tasks.active_leases("demo") and app.tasks.get("demo", "T-5").state == "pending"
        assert notification == "pending"
    else:
        assert rc == 0 and result["operation"]["state"] == "succeeded"
        stored = app.ops.get("demo", op.operation_id).to_dict()
        token = stored["payload"].pop("claim_token")
        assert token and token not in json.dumps(result)
        assert result["operation"] == stored
        assert result["operation"]["result"]["task_settlement"] == {
            "task_id": "T-4", "state": "done", "unblocked": ["T-5"],
            "already_settled": False, "operation_id": op.operation_id,
        }
        rc, receipt = _run_cli(["--db", str(app.db.path), "status", "--project", "demo",
                                "--operation", op.operation_id], capsys)
        assert rc == 0 and receipt["task_completion"]["state"] == "done"
        assert task.state == "done" and "merged_pending_settlement" not in task.context
        assert app.db.kv_get("demo", "merged_pending_settlement", f"T-4:{op.operation_id}") is None
        assert not app.tasks.active_leases("demo") and app.tasks.get("demo", "T-5").state == "ready"
        assert notification == "suppressed"


@pytest.mark.parametrize("remote", [False, True])
def test_recover_resolve_suppresses_ordinary_uncertain_notification(tmp_path, capsys, monkeypatch, remote):
    app = _seed_project(tmp_path / "ordinary.sqlite3", notify_cfg={"enabled": True})
    app.ops.submit(project_id="demo", operation_id="verify:1", aggregate_key="test", kind="verify",
                   payload={}, authority={})
    op = app.ops.claim_next(worker_id="runner", lease_seconds=60)
    op = app.ops.finish("demo", op.operation_id, op.claim_token, outcome="uncertain")
    app._enqueue_uncertain_op_notification("demo", op)
    notification, = app.notifications.list_notifications(project_id="demo")
    assert notification["state"] == "pending"
    monkeypatch.setenv("DCP_PROJECT", "demo")
    if remote:
        def request(client, method, path, payload):
            assert method == "POST" and path == "/v1/projects/demo/operations/verify%3A1/resolve"
            response = app.dispatch(method, path, raw_body=json.dumps(payload).encode())
            assert response.status == 200
            return response.body

        monkeypatch.setattr(CoreHttpClient, "request", request)
        transport = ["--core-url", "http://core.test"]
    else:
        transport = ["--db", str(app.db.path)]
    rc, result = _run_cli([*transport, "recover", "resolve", "--operation", op.operation_id,
                           "--version", str(op.version), "--outcome", "failed", "--evidence", '{"checked":true}'], capsys)
    assert rc == 0, result
    resolved = result["operation"]
    assert resolved["state"] == "failed" and resolved["result"] == {"checked": True}
    assert app.notifications.get(notification["notification_id"])["state"] == "suppressed"


def test_operator_pull_relay_receipt_lifecycle(tmp_path, capsys):
    db = tmp_path / "relay.db"
    _seed_project(db, notify_cfg={"enabled": True})
    def run(*args):
        rc, data = _run_cli(["--db", str(db), "notify", *args], capsys)
        assert rc == 0, data
        return data
    item = run("test", "--project", "demo")["notification"]
    assert item["channel"] == "operator_relay"
    [lease] = run("claim", "--relay-id", "external", "--project", "demo")["notifications"]
    nid = item["notification_id"]
    assert lease["notification_id"] == nid
    result = run("settle", "--id", nid, "--outcome", "uncertain", "--claim-token", lease["claim_token"],
                 "--external-id", "receipt-1")
    assert result["notification"]["state"] == "uncertain"
    result = run("reconcile", "--id", nid, "--external-id", "receipt-1", "--outcome", "submitted",
                 "--provider-id", "provider-1")
    assert result["notification"]["state"] == "submitted"
    assert run("status", "--project", "demo")["projects"]["demo"]["submitted_24h_count"] == 1
