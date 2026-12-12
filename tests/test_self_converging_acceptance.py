"""Regression tests for PIPE-57 self-converging acceptance loop policies."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from dcp.core.db import StateDB
from dcp.core.projects import ProjectSpec
from dcp.core.tasks import TaskSpec
from dcp.executors.acceptance_reviewer import acceptance_batch_policy, finding_fingerprint, merge_batch_verdicts
from dcp.server.app import ControlPlaneApp


def _make_app(tmp_path: Path, *, acc_cfg: dict | None = None) -> ControlPlaneApp:
    db = StateDB(tmp_path / "pipe57.sqlite3")
    app = ControlPlaneApp(db, auth=None)
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config={
                "task_display_prefixes": [
                    {"label": "domain:core", "prefix": "CORE"},
                    {"label": "domain:pipeline", "prefix": "PIPE"},
                ],
                "review": {"post_land": {
                    "max_auto_rejects": 2,
                    **(acc_cfg or {}),
                }},
            },
        )
    )
    return app


def _settle(app: ControlPlaneApp, tid: str, *, verdict: str, findings: list[dict],
            statuses=(), run_id=None) -> tuple[int, dict]:
    snaps = app._capture_review_snapshots("demo", [tid])
    payload = {
        "reviewed_snapshots": snaps,
        "run_id": run_id,
        "merged": {
            "reviewers": [{"id": "codex_astra_high", "model": "gpt-6.2-astra", "effort": "high", "ok": True}],
            "results": {
                tid: {
                    "verdict": verdict,
                    "summaries": [f"Reviewer verdict={verdict}"],
                    "findings": findings,
                    "locked_finding_statuses": list(statuses),
                    "blocker_count": sum(1 for f in findings if f.get("severity") == "blocker"),
                    "major_count": sum(1 for f in findings if f.get("severity") == "major"),
                    "reviewer_verdicts": {"codex_astra_high": verdict},
                }
            },
            "out_of_scope_proposals": [],
        },
    }
    resp = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/apply-verdicts",
        raw_body=json.dumps(payload).encode("utf-8"),
        headers={},
    )
    return resp.status, resp.body


def _prep_awaiting(app: ControlPlaneApp, tid: str, sha: str) -> None:
    app.tasks.mark_awaiting_acceptance("demo", tid, summary={"commit_sha": sha})


def test_acceptance_batch_policy_exposes_and_clamps_self_converging_knobs() -> None:
    default_pol = acceptance_batch_policy({})
    assert default_pol["auto_lock_on_first_reject"] is False
    assert default_pol["scope_lock_single_reviewer_downgrade"] is False
    assert default_pol["auto_split_on_non_blocking_max_rejects"] is False
    assert default_pol["auto_converge_extra_rounds"] == 0

    custom_pol = acceptance_batch_policy(
        {
            "review": {"post_land": {
                "auto_lock_on_first_reject": True,
                "scope_lock_single_reviewer_downgrade": True,
                "auto_split_on_non_blocking_max_rejects": True,
                "auto_converge_extra_rounds": 9,
            }}
        }
    )
    assert custom_pol["auto_lock_on_first_reject"] is True
    assert custom_pol["scope_lock_single_reviewer_downgrade"] is True
    assert custom_pol["auto_split_on_non_blocking_max_rejects"] is True
    assert custom_pol["auto_converge_extra_rounds"] == 2  # clamped to <= 2


def test_auto_lock_on_first_reject_locks_r1_findings_for_r2(tmp_path: Path) -> None:
    app = _make_app(tmp_path, acc_cfg={"auto_lock_on_first_reject": True})
    t = app.tasks.add_task("demo", TaskSpec(title="Feature A", owned_paths=("src/a.py",), labels=("domain:core",)))
    _prep_awaiting(app, t.task_id, "1" * 40)

    r1_findings = [
        {"severity": "blocker", "location": "src/a.py:10", "detail": "Wire entrypoint", "source": "codex_astra_high"},
    ]
    st, body = _settle(app, t.task_id, verdict="reject", findings=r1_findings)
    assert st == 200
    settle = body["summary"]["settlements"][t.task_id]
    assert settle["action"] == "requeued_for_rework"
    assert settle["auto_locked_findings_count"] == 1

    requeued = app.tasks.get("demo", t.task_id)
    assert requeued.state == "ready"
    assert requeued.context["locked_rework_version"] == 1
    assert requeued.context["locked_rework_findings"] == [{**r1_findings[0], "finding_id": finding_fingerprint(r1_findings[0])}]

    ctx_pkt = app.tasks.build_task_context("demo", t.task_id)
    assert ctx_pkt["rework_guidance"]["minimal_scope_lock_required"] is True
    assert len(ctx_pkt["rework_guidance"]["locked_rework_findings"]) == 1


def test_scope_lock_single_reviewer_downgrades_edge_major_without_needs_human() -> None:
    runs = [
        {
            "ok": True,
            "profile": {"id": "codex_astra_high", "model": "gpt-6.2-astra", "effort": "high", "cli": "codex"},
            "payload": {
                "results": [
                    {
                        "task_id": "T-1",
                        "verdict": "reject",
                        "summary": "Only edge-case nit left",
                        "findings": [
                            {
                                "severity": "major",
                                "scope": "edge_case",
                                "confidence": 0.9,
                                "location": "src/edge.py:55",
                                "detail": "Synthetic rare timezone edge combo",
                                "evidence": "if tz is None:",
                            }
                        ],
                    }
                ]
            },
        }
    ]
    meta = {"T-1": {"review_reject_count": 1, "locked_rework_findings": [{"location": "src/main.py:10", "detail": "Prev bug"}]}}

    # A suggestion outside the frozen scope is report-only under either policy setting.
    merged_default = merge_batch_verdicts(runs, task_ids=["T-1"], task_review_meta=meta)
    assert merged_default["results"]["T-1"]["verdict"] == "pass"

    # With scope_lock_single_reviewer_downgrade=True, pure edge-case major downgrades to P2 proposal and passes!
    merged_auto = merge_batch_verdicts(
        runs,
        task_ids=["T-1"],
        task_review_meta=meta,
        scope_lock_single_reviewer_downgrade=True,
    )
    assert merged_auto["results"]["T-1"]["verdict"] == "pass"
    assert len(merged_auto["results"]["T-1"]["scope_lock_downgraded_findings"]) == 1
    assert len(merged_auto["out_of_scope_proposals"]) == 1

    # Core AC / direct_regression / blocker MUST still reject even when downgrade flag is enabled.
    runs_core = [
        {
            "ok": True,
            "profile": {"id": "codex_astra_high", "model": "gpt-6.2-astra", "effort": "high", "cli": "codex"},
            "payload": {
                "results": [
                    {
                        "task_id": "T-1",
                        "verdict": "reject",
                        "summary": "Introduced direct regression",
                        "findings": [
                            {
                                "severity": "major",
                                "scope": "direct_regression",
                                "confidence": 0.9,
                                "location": "src/main.py:20",
                                "detail": "Broke fallback return value",
                                "evidence": "return None",
                                "regression_cause": "The new fallback returns None instead of the cached value.",
                            }
                        ],
                    }
                ]
            },
        }
    ]
    merged_core = merge_batch_verdicts(
        runs_core,
        task_ids=["T-1"],
        task_review_meta=meta,
        scope_lock_single_reviewer_downgrade=True,
    )
    assert merged_core["results"]["T-1"]["verdict"] == "reject"


def test_auto_split_on_non_blocking_max_rejects_and_safety_fences(tmp_path: Path) -> None:
    app = _make_app(
        tmp_path,
        acc_cfg={
            "max_auto_rejects": 2,
            "auto_split_on_non_blocking_max_rejects": True,
            "manual_acceptance_tasks": ["CORE-99"],
        },
    )
    major_only = [
        {"severity": "major", "file": "src/a.py", "line": 30, "title": "Minor perf edge", "detail": "Cache lookup", "source": "codex"},
    ]

    # Case 1: Normal task at rrc=2 with 0 blockers -> auto-accept & split P2 follow-up (zero escalation!).
    t1 = app.tasks.add_task("demo", TaskSpec(title="Normal task", owned_paths=("src/a.py",), labels=("domain:core",)))
    _prep_awaiting(app, t1.task_id, "a" * 40)
    app.tasks.update_task_context("demo", t1.task_id, {"review_reject_count": 1})
    st1, b1 = _settle(app, t1.task_id, verdict="reject", findings=major_only)
    assert st1 == 200
    s1 = b1["summary"]["settlements"][t1.task_id]
    assert s1["action"] == "auto_accepted_and_split_followup"
    assert s1["followup_task_id"]
    assert app.tasks.get("demo", t1.task_id).state == "done"
    fup = app.tasks.get("demo", s1["followup_task_id"])
    assert fup.context["root_task_id"] == t1.task_id
    assert fup.context["rework_chain_depth"] == 1

    # Case 2: Manual acceptance / human signoff task -> fail-closed MUST escalate.
    t2 = app.tasks.add_task("demo", TaskSpec(task_id="CORE-99", title="Signoff gated", owned_paths=("src/b.py",), labels=("domain:core",)))
    _prep_awaiting(app, t2.task_id, "b" * 40)
    app.tasks.update_task_context("demo", t2.task_id, {"review_reject_count": 1})
    st2, b2 = _settle(app, t2.task_id, verdict="reject", findings=major_only)
    assert st2 == 200
    assert b2["summary"]["settlements"][t2.task_id]["action"] == "escalated_max_rejects"
    assert app.tasks.get("demo", t2.task_id).state == "escalated"

    # Case 3: Deep split chain (rework_chain_depth >= 2) -> fail-closed MUST escalate to stop infinite splitting.
    t3 = app.tasks.add_task("demo", TaskSpec(title="Deep child", owned_paths=("src/c.py",), labels=("domain:core",)))
    _prep_awaiting(app, t3.task_id, "c" * 40)
    app.tasks.update_task_context("demo", t3.task_id, {"review_reject_count": 1, "rework_chain_depth": 2})
    st3, b3 = _settle(app, t3.task_id, verdict="reject", findings=major_only)
    assert st3 == 200
    assert b3["summary"]["settlements"][t3.task_id]["action"] == "escalated_max_rejects"
    assert app.tasks.get("demo", t3.task_id).state == "escalated"


def test_auto_converge_extra_round_grants_locked_rework_only_when_blockers_strictly_decrease(tmp_path: Path) -> None:
    app = _make_app(
        tmp_path,
        acc_cfg={
            "max_auto_rejects": 2,
            "auto_lock_on_first_reject": True,
            "auto_converge_extra_rounds": 1,
        },
    )

    # Case 1: Strictly converging blockers (2 -> 1) gets 1 extra locked rework round instead of escalating;
    # if round 3 still has 1 blocker (extra round exhausted), it escalates!
    t1 = app.tasks.add_task("demo", TaskSpec(title="Converging task", owned_paths=("src/x.py",), labels=("domain:core",)))
    _prep_awaiting(app, t1.task_id, "1" * 40)
    two_blockers = [
        {"severity": "blocker", "location": "src/x.py:10", "detail": "B1", "source": "codex"},
        {"severity": "blocker", "location": "src/x.py:20", "detail": "B2", "source": "codex"},
    ]
    st_r1, b_r1 = _settle(app, t1.task_id, verdict="reject", findings=two_blockers)
    assert st_r1 == 200
    assert b_r1["summary"]["settlements"][t1.task_id]["action"] == "requeued_for_rework"

    # R2: converged from 2 blockers -> 1 blocker -> auto-requeue converging round (NO escalation!).
    _prep_awaiting(app, t1.task_id, "2" * 40)
    one_blocker = [{"severity": "blocker", "location": "src/x.py:20", "detail": "B2 still open", "source": "codex"}]
    one_blocker[0].update(finding_id=finding_fingerprint(two_blockers[1]), confidence=0.9)
    statuses = [{"finding_id": finding_fingerprint(two_blockers[0]), "status": "closed", "evidence": "Fixed in commit 2"}]
    st_r2, b_r2 = _settle(app, t1.task_id, verdict="reject", findings=one_blocker, statuses=statuses)
    assert st_r2 == 200
    s_r2 = b_r2["summary"]["settlements"][t1.task_id]
    assert s_r2["action"] == "requeued_for_converging_rework"
    assert s_r2["prev_blocker_count"] == 2
    assert s_r2["blocker_count"] == 1
    assert s_r2["auto_converge_rounds_used"] == 1
    rec_r2 = app.tasks.get("demo", t1.task_id)
    assert rec_r2.state == "ready"
    assert [f["finding_id"] for f in rec_r2.context["locked_rework_findings"]] == [one_blocker[0]["finding_id"]]
    assert rec_r2.context["locked_rework_version"] == 2
    assert rec_r2.context["auto_converge_rounds_used"] == 1

    # R3: extra round exhausted -> escalates cleanly.
    _prep_awaiting(app, t1.task_id, "3" * 40)
    st_r3, b_r3 = _settle(app, t1.task_id, verdict="reject", findings=one_blocker)
    assert st_r3 == 200
    assert b_r3["summary"]["settlements"][t1.task_id]["action"] == "escalated_max_rejects"
    assert app.tasks.get("demo", t1.task_id).state == "escalated"

    # Case 2: Non-converging blockers (1 -> 1 or 1 -> 2) escalates immediately at rrc=2 without wasting extra round.
    t2 = app.tasks.add_task("demo", TaskSpec(title="Stalled task", owned_paths=("src/y.py",), labels=("domain:core",)))
    _prep_awaiting(app, t2.task_id, "4" * 40)
    _settle(app, t2.task_id, verdict="reject", findings=one_blocker)
    _prep_awaiting(app, t2.task_id, "5" * 40)
    st_stalled, b_stalled = _settle(app, t2.task_id, verdict="reject", findings=one_blocker)
    assert st_stalled == 200
    assert b_stalled["summary"]["settlements"][t2.task_id]["action"] == "escalated_max_rejects"
    assert app.tasks.get("demo", t2.task_id).state == "escalated"


def _finding(detail, *, severity="major", **fields):
    return {"detail": detail, "location": "src/a.py:7", "severity": severity,
            "evidence_quote": "return old", "confidence": 0.95, **fields}


def _reviewed_commits(app, tmp_path):
    from test_land_fencing import _init_bare_and_work, _push_branch_commit, _make_project
    bare, work, base = _init_bare_and_work(tmp_path)
    spec = app.projects.get("demo").spec
    spec.config["verify"] = _make_project(bare).config["verify"]
    app.projects.update_config(spec)
    prior = _push_branch_commit(work, base, "prior", {"src/a.py": "# handler\n" * 6 + "retry()\n"}, "before")
    head = _push_branch_commit(work, prior, "fix", {"src/a.py": "# handler\n" * 6 + "return old\n"}, "after")
    return prior, head


def test_ordinary_reject_keeps_frozen_ids_and_admits_only_proven_new_defects(tmp_path):
    app = _make_app(tmp_path, acc_cfg={"auto_lock_on_first_reject": True, "max_auto_rejects": 4})
    tid = app.tasks.add_task("demo", TaskSpec(title="Update cache", labels=("domain:core",))).task_id
    first, second, third = [_finding(name) for name in ("stale cache", "bad restore", "missing commit")]
    prior, head = _reviewed_commits(app, tmp_path)
    _prep_awaiting(app, tid, prior)
    _settle(app, tid, verdict="reject", findings=[first, second, third])
    _prep_awaiting(app, tid, head)
    regression = _finding("Lost retry", scope="direct_regression", regression_cause="src/a.py:7 The new return bypasses retry()")
    data = _finding("Lost row", severity="blocker", scope="data_integrity")
    status, _ = _settle(
        app, tid, verdict="reject", findings=[
            {**second, "detail": "Still broken", "finding_id": finding_fingerprint(second)},
            _finding("Another suggestion", scope="previous_finding"),
            _finding("Unproven regression", scope="direct_regression"),
            _finding("Unproven blocker", severity="blocker", scope="data_integrity", evidence_quote=""),
            regression, data],
        statuses=[{"finding_id": finding_fingerprint(first), "status": "closed", "evidence": "assert cache == fresh"}],
    )
    assert status == 200
    ctx = app.tasks.get("demo", tid).context
    assert ctx["locked_rework_version"] == 2
    assert [f["finding_id"] for f in ctx["locked_rework_findings"]] == [
        finding_fingerprint(f) for f in (second, third, regression, data)]
    assert ctx["locked_rework_findings"][0]["detail"] == second["detail"]


@pytest.mark.parametrize(("new_regression", "action"), [
    (False, "requeued_for_converging_rework"), (True, "escalated_max_rejects"),
])
def test_convergence_requires_proper_subset_even_when_counts_shrink(tmp_path, new_regression, action):
    app = _make_app(tmp_path, acc_cfg={"auto_lock_on_first_reject": True, "auto_converge_extra_rounds": 1})
    tid = app.tasks.add_task("demo", TaskSpec(title="Repair storage", labels=("domain:core",))).task_id
    keep = _finding("Still fails", severity="blocker")
    others = [_finding("A"), _finding("B", severity="blocker" if new_regression else "major")]
    prior, head = _reviewed_commits(app, tmp_path)
    _prep_awaiting(app, tid, prior)
    _settle(app, tid, verdict="reject", findings=[keep, *others])
    _prep_awaiting(app, tid, head)
    findings = [keep]
    if new_regression:
        findings.append(_finding("Lost write", scope="direct_regression", regression_cause="src/a.py:7 New hunk skips flush()"))
    st, body = _settle(app, tid, verdict="reject", findings=findings, statuses=[
        {"finding_id": finding_fingerprint(f), "status": "closed", "evidence": "Verified at head"} for f in others])
    assert st == 200
    assert body["summary"]["settlements"][tid]["action"] == action


def test_legacy_blocker_count_fallback_and_missing_id_upgrade(tmp_path):
    app = _make_app(tmp_path, acc_cfg={"auto_converge_extra_rounds": 1})
    tid = app.tasks.add_task("demo", TaskSpec(title="Legacy review", labels=("domain:core",))).task_id
    _prep_awaiting(app, tid, "2" * 40)
    app.tasks.update_task_context("demo", tid, {
        "review_reject_count": 1, "review_feedback": {"blocker_count": 2},
        "last_acceptance_review": {"infra_retryable": True, "blocker_count": 0},
    })
    f = _finding("Old defect", severity="blocker")
    st, body = _settle(app, tid, verdict="reject", findings=[f])
    assert st == 200 and body["summary"]["settlements"][tid]["action"] == "requeued_for_converging_rework"
    assert app.tasks.get("demo", tid).context["locked_rework_findings"][0]["finding_id"] == finding_fingerprint(f)


@pytest.mark.parametrize("failure_point", ["after_award_receipt", "after_commit"])
def test_auto_split_recovers_receipt_without_second_followup_or_reject(tmp_path, monkeypatch, failure_point):
    app = _make_app(tmp_path, acc_cfg={"auto_split_on_non_blocking_max_rejects": True})
    tid = app.tasks.add_task("demo", TaskSpec(title="Split", labels=("domain:core",))).task_id
    _prep_awaiting(app, tid, "2" * 40)
    app.tasks.update_task_context("demo", tid, {"review_reject_count": 1})
    if failure_point == "after_award_receipt":
        original = app.tasks.insert_prepared_task
    else:
        from dcp.server.services import verdict_support
        original = verdict_support.submit_decision
    failed = False

    def interrupt_once(*args, **kwargs):
        nonlocal failed
        if failed:
            return original(*args, **kwargs)
        failed = True
        if failure_point == "after_commit":
            original(*args, **kwargs)
        raise OSError("interrupted split response")

    if failure_point == "after_award_receipt":
        monkeypatch.setattr(app.tasks, "insert_prepared_task", interrupt_once)
    else:
        monkeypatch.setattr(verdict_support, "submit_decision", interrupt_once)
    args = dict(verdict="reject", findings=[_finding("leftover")], run_id="split-1")
    st, body = _settle(app, tid, **args)
    assert failed and st == 200
    settlement = body["summary"]["settlements"][tid]
    assert settlement["action"] == "auto_accepted_and_split_followup"
    assert app.tasks.get("demo", tid).context["review_reject_count"] == 2
    assert len(app.tasks.list_tasks("demo")) == 2
    st, replay = _settle(app, tid, **args)
    assert st == 200 and replay["deduplicated"]
    assert replay["summary"]["settlements"][tid]["followup_task_id"] == settlement["followup_task_id"]


def test_judge_failure_preserves_author_round_and_checklist(tmp_path):
    app = _make_app(tmp_path)
    tid = app.tasks.add_task("demo", TaskSpec(title="Re-review", labels=("domain:core",))).task_id
    _prep_awaiting(app, tid, "2" * 40)
    frozen = [_finding("Keep", finding_id="frozen")]
    app.tasks.update_task_context("demo", tid, {"locked_rework_findings": frozen, "review_reject_count": 1})
    res = app.dispatch("POST", "/v1/projects/demo/acceptance/apply-verdicts", raw_body=json.dumps({
        "task_ids": [tid], "reviewer_runs": [{"ok": False, "profile": {"id": "r"}, "error": "invalid JSON verdict"}],
    }).encode())
    assert res.status == 200 and res.body["summary"]["settlements"][tid]["action"] == "deferred_infra_retry"
    task = app.tasks.get("demo", tid)
    assert task.state == "awaiting_acceptance" and task.context["review_reject_count"] == 1
    assert task.context["locked_rework_findings"] == frozen and not task.context.get("decision_questions")


def test_server_uses_own_frozen_version_and_ignores_scope_override(tmp_path):
    app = _make_app(tmp_path)
    tid = app.tasks.add_task("demo", TaskSpec(title="Server scope", labels=("domain:core",))).task_id
    _prep_awaiting(app, tid, "a" * 40)
    app.tasks.update_task_context("demo", tid, {
        "review_reject_count": 1, "locked_rework_version": 1,
        "locked_rework_findings": [_finding("existing", finding_id="old")],
    })
    snapshot = app._capture_review_snapshots("demo", [tid])
    app.tasks.update_task_context("demo", tid, {"locked_rework_version": 2})
    result = {
        "task_id": tid, "verdict": "reject", "findings": [_finding("New suggestion", scope="previous_finding")],
        "locked_finding_statuses": [{"finding_id": "old", "status": "closed", "evidence": "Reviewed at head"}],
    }
    body = {"task_ids": [tid], "reviewed_snapshots": snapshot, "task_review_meta": {tid: {"review_reject_count": 0}},
            "reviewer_runs": [{"ok": True, "profile": {"id": "r"}, "payload": {
                "results": [result], "out_of_scope_proposals": [{"source_task_id": tid, "title": "Another nit", "severity": "P1"}],
            }}]}
    url = "/v1/projects/demo/acceptance/apply-verdicts"
    stale = app.dispatch("POST", url, raw_body=json.dumps(body).encode())
    assert stale.status == 200 and app.tasks.get("demo", tid).state == "awaiting_acceptance"
    assert stale.body["summary"]["settlements"][tid]["action"] == "stale_review_requeue_needed"
    body["reviewed_snapshots"] = app._capture_review_snapshots("demo", [tid])
    settled = app.dispatch("POST", url, raw_body=json.dumps(body).encode())
    assert settled.body["summary"]["settlements"][tid]["action"] == "accepted"
    assert [p["severity"] for p in settled.body["merged"]["out_of_scope_proposals"]] == ["P2", "P2"]
    assert len(app.tasks.list_tasks("demo")) == 1


def test_split_resumes_after_retryable_write_failure_on_next_request(tmp_path, monkeypatch):
    app = _make_app(tmp_path, acc_cfg={"auto_split_on_non_blocking_max_rejects": True})
    tid = app.tasks.add_task("demo", TaskSpec(title="Resume split", labels=("domain:core",))).task_id
    _prep_awaiting(app, tid, "1" * 40)
    app.tasks.update_task_context("demo", tid, {"review_reject_count": 1})
    args = dict(verdict="reject", findings=[_finding("leftover")], run_id="recover")
    with monkeypatch.context() as patch:
        def fail_write(*args, **kwargs):
            raise OSError("local write unavailable")
        patch.setattr(app.tasks, "insert_prepared_task", fail_write)
        status, body = _settle(app, tid, **args)
        assert status == 503 and body["retryable"]
    pending = app.tasks.get("demo", tid)
    assert pending.context["pending_split_settlement"]["award_complete"]
    assert pending.state == "awaiting_acceptance" and not pending.context.get("decision_questions")
    status, body = _settle(app, tid, **args)
    assert status == 200 and body["summary"]["settlements"][tid]["action"] == "auto_accepted_and_split_followup"
    assert app.tasks.get("demo", tid).context["review_reject_count"] == 2
    assert len(app.tasks.list_tasks("demo")) == 2


def test_auto_split_works_when_auto_lock_on_first_reject_is_also_enabled(tmp_path: Path) -> None:
    """Enabling auto_lock_on_first_reject must not starve auto_split_on_non_blocking_max_rejects."""
    app = _make_app(
        tmp_path,
        acc_cfg={
            "max_auto_rejects": 2,
            "auto_lock_on_first_reject": True,
            "auto_split_on_non_blocking_max_rejects": True,
        },
    )
    # Case 1: Frozen remaining finding is non-blocking major -> auto-splits at max_auto_rejects.
    t1 = app.tasks.add_task("demo", TaskSpec(title="Locked major split", owned_paths=("src/a.py",), labels=("domain:core",)))
    m1 = _finding("Slow connect timeout edge", severity="major")
    _prep_awaiting(app, t1.task_id, "1" * 40)
    st1, b1 = _settle(app, t1.task_id, verdict="reject", findings=[m1])
    assert st1 == 200 and b1["summary"]["settlements"][t1.task_id]["action"] == "requeued_for_rework"
    assert len(app.tasks.get("demo", t1.task_id).context["locked_rework_findings"]) == 1

    _prep_awaiting(app, t1.task_id, "2" * 40)
    st2, b2 = _settle(
        app,
        t1.task_id,
        verdict="reject",
        findings=[{**m1, "finding_id": finding_fingerprint(m1)}],
        statuses=[{"finding_id": finding_fingerprint(m1), "status": "reproducible", "evidence": "still seen"}],
    )
    assert st2 == 200
    s2 = b2["summary"]["settlements"][t1.task_id]
    assert s2["action"] == "auto_accepted_and_split_followup"
    assert s2["followup_task_id"]
    assert app.tasks.get("demo", t1.task_id).state == "done"

    # Case 2: Frozen checklist still contains an unclosed blocker -> MUST escalate, NOT auto-split.
    t2 = app.tasks.add_task("demo", TaskSpec(title="Locked blocker fail-closed", owned_paths=("src/b.py",), labels=("domain:core",)))
    b_item = _finding("Production write escape", severity="blocker")
    m_item = _finding("Minor logging gap", severity="major")
    _prep_awaiting(app, t2.task_id, "3" * 40)
    _settle(app, t2.task_id, verdict="reject", findings=[b_item, m_item])
    _prep_awaiting(app, t2.task_id, "4" * 40)
    # Reviewer only re-reports major without closing the frozen blocker -> frozen blocker stays open -> escalate.
    st_blk, b_blk = _settle(
        app,
        t2.task_id,
        verdict="reject",
        findings=[{**m_item, "finding_id": finding_fingerprint(m_item)}],
    )
    assert st_blk == 200
    assert b_blk["summary"]["settlements"][t2.task_id]["action"] == "escalated_max_rejects"
    assert app.tasks.get("demo", t2.task_id).state == "escalated"


def test_scope_lock_single_reviewer_downgrade_demotes_new_major_regression_at_high_round() -> None:
    single_run = [
        {
            "ok": True,
            "profile": {"id": "codex_astra_high", "model": "gpt-6.2-astra", "effort": "high", "cli": "codex"},
            "payload": {
                "results": [
                    {
                        "task_id": "T-hi",
                        "verdict": "reject",
                        "summary": "New major regression in helper test",
                        "locked_finding_statuses": [
                            {"finding_id": "F-prev", "status": "closed", "evidence": "Verified fixed"}
                        ],
                        "findings": [
                            {
                                "severity": "major",
                                "scope": "direct_regression",
                                "confidence": 0.95,
                                "location": "tests/test_helper.py:42",
                                "detail": "Subprocess test helper prints temp DSN",
                                "evidence_quote": "subprocess.run([..., dsn])",
                                "regression_cause": "New test helper passes DSN in -c snippet",
                            }
                        ],
                    }
                ]
            },
        }
    ]
    meta = {
        "T-hi": {
            "review_reject_count": 2,
            "lock_rework_rounds": 1,
            "locked_rework_version": 2,
            "locked_rework_findings": [{"finding_id": "F-prev", "location": "src/main.py:10", "detail": "Original bug"}],
        }
    }
    # Without downgrade flag, major direct_regression still rejects.
    strict = merge_batch_verdicts(single_run, task_ids=["T-hi"], task_review_meta=meta, scope_lock_single_reviewer_downgrade=False)
    assert strict["results"]["T-hi"]["verdict"] == "reject"

    # With scope_lock_single_reviewer_downgrade=True at high round, single-reviewer non-blocking major regression downgrades to P2 and passes.
    downgraded = merge_batch_verdicts(single_run, task_ids=["T-hi"], task_review_meta=meta, scope_lock_single_reviewer_downgrade=True)
    assert downgraded["results"]["T-hi"]["verdict"] == "pass"
    assert len(downgraded["results"]["T-hi"]["scope_lock_downgraded_findings"]) == 1
    assert len(downgraded["out_of_scope_proposals"]) == 1

    # A blocker-level direct_regression MUST still reject even with single-reviewer downgrade enabled.
    single_run[0]["payload"]["results"][0]["findings"][0]["severity"] = "blocker"
    still_reject = merge_batch_verdicts(single_run, task_ids=["T-hi"], task_review_meta=meta, scope_lock_single_reviewer_downgrade=True)
    assert still_reject["results"]["T-hi"]["verdict"] == "reject"

