"""Regression tests for Batch 1 (CORE-28): P0 security, acceptance gates, two-layer guardrails, and UI safety."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from dcp.core import (
    Authenticator,
    ConflictError,
    ProjectSpec,
    StateDB,
    TaskSpec,
    ValidationError,
)
from dcp.server import ControlPlaneApp
from dcp.server.ui.scorecard import _compute_goal_task_visibility
from dcp.pipeline.goal_catalog import compute_goal_alignment, load_project_goal_catalog


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def _init_catalog_repo(tmp_path: Path, catalog_obj: dict[str, Any]) -> tuple[Path, Path, str]:
    bare = tmp_path / "repo.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    _git(work, "config", "user.name", "Test")
    _git(work, "config", "user.email", "test@example.com")
    cat_file = work / "docs/catalog.json"
    cat_file.parent.mkdir(parents=True, exist_ok=True)
    cat_file.write_text(json.dumps(catalog_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (work / "README.md").write_text("demo\n", encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "init")
    _git(work, "branch", "-M", "main")
    _git(work, "push", "-u", "origin", "main")
    _git(bare, "symbolic-ref", "HEAD", "refs/heads/main")
    return bare, work, _git(work, "rev-parse", "HEAD")


def _make_app(tmp_path: Path, *, auth: Authenticator | None = None) -> ControlPlaneApp:
    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"), auth=auth)
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="github",
            host="github.com",
            repository_id="org/demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config={"github_sync": {"auto_close_on_complete": False}},
        )
    )
    return app


def test_add_task_deduplicates_owned_paths_and_claim_succeeds(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    rec = app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="T-1",
            title="Duplicate normalized paths",
            owned_paths=("src/a.py", "./src/a.py", "src/a.py/", "src/b.py"),
        ),
    )
    assert rec.owned_paths == ("src/a.py", "src/b.py")
    claimed = app.tasks.claim_task("demo", "T-1", owner_thread="w1", harness="antigravity")
    assert claimed.state == "claimed"


def test_add_task_blocked_reason_atomic_and_rejects_control_chars(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    bad = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks",
        raw_body=json.dumps({"title": "Wait NPU", "blocked_reason": "line1\nline2"}).encode("utf-8"),
    )
    assert bad.status == 400
    assert app.tasks.list_tasks("demo") == []

    ok = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks",
        raw_body=json.dumps(
            {"title": "Wait NPU", "blocked_reason": "wait remote NPU", "defer_seconds": 3600}
        ).encode("utf-8"),
    )
    assert ok.status == 201
    assert ok.body["task"]["state"] == "blocked"
    assert ok.body["task"]["blocked_reason"] == "wait remote NPU"
    assert ok.body["task"]["defer_until"] is not None


def test_upsert_external_task_preserves_owned_paths_on_lease_overlap(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec(task_id="gh-10", title="Holder", owned_paths=("src/core",)))
    app.tasks.claim_task("demo", "gh-10", owner_thread="w1", harness="antigravity")

    task_rec, _meta = app.tasks.upsert_external_task(
        "demo",
        TaskSpec(
            task_id="gh-11",
            title="Overlapping import",
            owned_paths=("src/core/engine.py",),
            context={"source": "github_issue", "issue_number": 11, "github_state": "open"},
        ),
    )
    assert task_rec.owned_paths == ("src/core/engine.py",)
    # Another worker MUST NOT see gh-11 in next_ready_tasks or claim it while gh-10 holds src/core!
    assert [t.task_id for t in app.tasks.next_ready_tasks("demo", limit=5)] == []
    with pytest.raises(ConflictError):
        app.tasks.claim_task("demo", "gh-11", owner_thread="w2", harness="antigravity")


def test_ui_decision_rbac_blocks_tasks_write_escalation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_TOK_WORKER", "tok-worker-secret-123456")
    monkeypatch.setenv("TEST_TOK_ADMIN", "tok-admin-secret-123456")
    auth = Authenticator.from_dict(
        {
            "principals": [
                {"token_env": "TEST_TOK_WORKER", "name": "worker", "projects": ["demo"], "scopes": ["tasks:read", "tasks:write"]},
                {
                    "token_env": "TEST_TOK_ADMIN",
                    "name": "admin",
                    "projects": ["demo"],
                    "scopes": ["tasks:read", "tasks:write", "projects:read", "projects:write"],
                },
            ]
        }
    )
    app = _make_app(tmp_path, auth=auth)
    app.tasks.add_task("demo", TaskSpec(task_id="T-1", title="Needs decision"))
    app.tasks.escalate_task("demo", "T-1", reason="arb")

    hdrs_worker = {"Authorization": "Bearer tok-worker-secret-123456", "Content-Type": "application/json"}
    r1 = app.dispatch(
        "POST",
        "/ui/api/projects/demo/tasks/T-1/decision",
        raw_body=json.dumps({"action": "accept_and_split_followup"}).encode("utf-8"),
        headers=hdrs_worker,
    )
    assert r1.status == 403

    r2 = app.dispatch(
        "POST",
        "/ui/api/projects/demo/tasks/T-1/decision",
        raw_body=json.dumps({"action": "requeue", "answers": [{"action": "approve_accept"}]}).encode("utf-8"),
        headers=hdrs_worker,
    )
    assert r2.status == 403

    # Also verify /complete bypass_acceptance requires projects:write
    r3 = app.dispatch(
        "POST",
        "/ui/api/projects/demo/tasks/T-1/complete",
        raw_body=json.dumps({"bypass_acceptance": True}).encode("utf-8"),
        headers=hdrs_worker,
    )
    assert r3.status == 403
    r4 = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks/T-1/complete",
        raw_body=json.dumps({"bypass_acceptance": True}).encode("utf-8"),
        headers=hdrs_worker,
    )
    assert r4.status == 403


def test_local_ui_api_csrf_blocks_cross_origin_and_text_plain(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    # text/plain simple request from cross-origin page -> 403
    r_text = app.dispatch(
        "POST",
        "/ui/api/projects/demo/tasks",
        raw_body=b'{"title":"csrf"}',
        headers={"Host": "127.0.0.1:8780", "Origin": "https://evil.example", "Content-Type": "text/plain"},
        client_host="127.0.0.1",
    )
    assert r_text.status == 403

    # Missing Content-Type over real HTTP loopback -> 403
    r_no_ct = app.dispatch(
        "POST",
        "/ui/api/projects/demo/tasks",
        raw_body=b'{"title":"csrf"}',
        headers={"Host": "127.0.0.1:8780"},
        client_host="127.0.0.1",
    )
    assert r_no_ct.status == 403

    # Same-origin loopback with application/json -> 201
    r_ok = app.dispatch(
        "POST",
        "/ui/api/projects/demo/tasks",
        raw_body=b'{"title":"legit local ui task"}',
        headers={"Host": "127.0.0.1:8780", "Origin": "http://127.0.0.1:8780", "Content-Type": "application/json"},
        client_host="127.0.0.1",
    )
    assert r_ok.status == 201


def test_task_id_validation_and_route_url_unquote(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    for bad_id in ("next", "sync-github", "feat:auth", "ops/fix", "任务-1"):
        with pytest.raises(ValidationError):
            app.tasks.add_task("demo", TaskSpec(task_id=bad_id, title="Bad id"))

    rec = app.tasks.add_task("demo", TaskSpec(task_id="OPS-1.2", title="Valid custom id"))
    assert rec.task_id == "OPS-1.2"
    # URL-encoded path parameter must be unquoted cleanly
    r = app.dispatch("GET", "/ui/api/projects/demo/tasks/OPS%2D1%2E2/detail")
    assert r.status == 200
    assert r.body["task"]["task_id"] == "OPS-1.2"

    # Encoded slash must be rejected as 400
    r_slash = app.dispatch("GET", "/v1/projects/demo/tasks/foo%2Fbar")
    assert r_slash.status == 400


def test_complete_enforces_goal_catalog_and_review_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_CAT_ADMIN", "tok-cat-admin-secret-123456")
    bare, _work, _sha = _init_catalog_repo(
        tmp_path,
        {
            "schema_version": 1,
            "version": "v1",
            "groups": [
                {
                    "id": "RESEARCH",
                    "code": "RESEARCH",
                    "name": "Research",
                    "nodes": [
                        {
                            "id": "RESEARCH-02",
                            "code": "RESEARCH-02",
                            "title": "Strategy",
                            "weight": 4,
                            "earned": 0,
                            "tasks": ["RESEARCH-1"],
                        }
                    ],
                }
            ],
        },
    )
    auth = Authenticator.from_dict(
        {
            "principals": [
                {"token_env": "TEST_CAT_ADMIN", "name": "admin", "projects": ["cat"], "scopes": ["tasks:read", "tasks:write", "projects:write"]},
            ]
        }
    )
    app = ControlPlaneApp(StateDB(tmp_path / "cat.sqlite3"), auth=auth)
    app.projects.register(
        ProjectSpec(
            project_id="cat",
            provider="local",
            host="localhost",
            repository_id="local/cat",
            repository_slug="local/cat",
            default_branch="main",
            adapter="generic.v1",
            config={
                "verify": {"repo_path": str(bare), "commands": [{"cmd": ["git", "show", "--check", "HEAD"]}]},
                "goal_catalog": {"repo_relpath": "docs/catalog.json", "require_explicit_catalog_accept": True},
                "review": {"post_land": {"review_scope": "all"}},
            },
        )
    )
    app.tasks.add_task("cat", TaskSpec(task_id="RESEARCH-1", title="Goal anchor"))
    app.tasks.add_task("cat", TaskSpec(task_id="OPS-2", title="Non-goal under review_scope=all"))

    hdrs = {"Authorization": "Bearer tok-cat-admin-secret-123456"}
    # 1. Completing goal-bound ready task routes to awaiting_acceptance
    c1 = app.dispatch("POST", "/v1/projects/cat/tasks/RESEARCH-1/complete", raw_body=b"{}", headers=hdrs)
    assert c1.status == 200
    assert c1.body["task"]["state"] == "awaiting_acceptance"
    assert c1.body["awaiting_goal_items"] == ["RESEARCH-02"]

    # 2. Second /complete without bypass_acceptance refuses premature_done while catalog node unaccepted
    c2 = app.dispatch("POST", "/v1/projects/cat/tasks/RESEARCH-1/complete", raw_body=b"{}", headers=hdrs)
    assert c2.status == 409

    # 3. Non-goal task under review_scope=all ALSO routes to awaiting_acceptance first
    c3 = app.dispatch("POST", "/v1/projects/cat/tasks/OPS-2/complete", raw_body=b"{}", headers=hdrs)
    assert c3.status == 200
    assert c3.body["task"]["state"] == "awaiting_acceptance"


def test_apply_verdicts_blocks_premature_award_on_multitask_and_manual_siblings(tmp_path: Path) -> None:
    bare, _work, head_sha = _init_catalog_repo(
        tmp_path,
        {
            "schema_version": 1,
            "version": "v1",
            "groups": [
                {
                    "id": "RESEARCH",
                    "code": "RESEARCH",
                    "name": "Research",
                    "nodes": [
                        {
                            "id": "RESEARCH-02",
                            "code": "RESEARCH-02",
                            "title": "Strategy",
                            "weight": 4,
                            "earned": 0,
                            "tasks": ["RESEARCH-29", "review-sub1"],
                        },
                        {
                            "id": "LIVE-01",
                            "code": "LIVE-01",
                            "title": "Live gate",
                            "weight": 2,
                            "earned": 0,
                            "tasks": ["LIVE-manual", "LIVE-auto"],
                        },
                    ],
                }
            ],
        },
    )
    app = ControlPlaneApp(StateDB(tmp_path / "acc.sqlite3"))
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="local/demo",
            repository_slug="local/demo",
            default_branch="main",
            adapter="generic.v1",
            config={
                "verify": {"repo_path": str(bare), "commands": [{"cmd": ["git", "show", "--check", "HEAD"]}]},
                "goal_catalog": {"repo_relpath": "docs/catalog.json", "require_explicit_catalog_accept": True},
                "review": {"post_land": {
                    "review_scope": "all",
                    "manual_acceptance_tasks": ["LIVE-manual"],
                }},
            },
        )
    )
    app.tasks.add_task("demo", TaskSpec(task_id="RESEARCH-29", title="Main strategy run"))
    app.tasks.claim_task("demo", "RESEARCH-29", owner_thread="w1", harness="antigravity")
    app.tasks.add_task("demo", TaskSpec(task_id="review-sub1", title="Tiny test fix"))
    app.tasks.mark_awaiting_acceptance("demo", "review-sub1", summary={"commit_sha": head_sha})

    # 1. Tiny sibling passing MUST NOT award RESEARCH-02 while RESEARCH-29 is still claimed!
    r1 = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/apply-verdicts",
        raw_body=json.dumps(
            {
                "auto_award": True,
                "task_ids": ["review-sub1"],
                "reviewed_snapshots": app._capture_review_snapshots("demo", ["review-sub1"]),
                "reviewer_runs": [
                    {
                        "ok": True,
                        "profile": {"id": "r1", "cli": "agy", "model": "m1", "effort": "high"},
                        "payload": {
                            "results": [
                                {"task_id": "review-sub1", "verdict": "pass", "summary": "test ok", "findings": [], "questions": []}
                            ]
                        },
                    }
                ],
            }
        ).encode("utf-8"),
    )
    assert r1.status == 200
    s1 = r1.body["summary"]["settlements"]["review-sub1"]
    assert s1["action"] == "passed_waiting_sibling_tasks"
    assert s1["waiting_siblings"] == {"RESEARCH-02": ["RESEARCH-29"]}
    cat_after_1 = load_project_goal_catalog(app.projects.get("demo").spec)
    assert cat_after_1 is not None and cat_after_1.earned_weight == 0

    # 2. Once RESEARCH-29 lands and also passes, RESEARCH-02 IS awarded and BOTH tasks become done!
    app.tasks.mark_awaiting_acceptance("demo", "RESEARCH-29", summary={"commit_sha": head_sha})
    r2 = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/apply-verdicts",
        raw_body=json.dumps(
            {
                "auto_award": True,
                "task_ids": ["RESEARCH-29"],
                "reviewed_snapshots": app._capture_review_snapshots("demo", ["RESEARCH-29"]),
                "reviewer_runs": [
                    {
                        "ok": True,
                        "profile": {"id": "r1", "cli": "agy", "model": "m1", "effort": "high"},
                        "payload": {
                            "results": [
                                {"task_id": "RESEARCH-29", "verdict": "pass", "summary": "qualified", "findings": [], "questions": []}
                            ]
                        },
                    }
                ],
            }
        ).encode("utf-8"),
    )
    assert r2.status == 200
    assert r2.body["summary"]["settlements"]["RESEARCH-29"]["action"] == "accepted"
    cat_after_2 = load_project_goal_catalog(app.projects.get("demo").spec)
    assert cat_after_2 is not None and cat_after_2.earned_weight == 4
    assert app.tasks.get("demo", "RESEARCH-29").state == "done"
    assert app.tasks.get("demo", "review-sub1").state == "done"

    # 3. Node with a manual_acceptance_tasks sibling MUST route to human signoff, NEVER auto-award!
    app.tasks.add_task("demo", TaskSpec(task_id="LIVE-manual", title="Manual gate"))
    app.tasks.complete_task("demo", "LIVE-manual")
    app.tasks.add_task("demo", TaskSpec(task_id="LIVE-auto", title="Auto sibling"))
    app.tasks.mark_awaiting_acceptance("demo", "LIVE-auto", summary={"commit_sha": head_sha})
    r3 = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/apply-verdicts",
        raw_body=json.dumps(
            {
                "auto_award": True,
                "task_ids": ["LIVE-auto"],
                "reviewed_snapshots": app._capture_review_snapshots("demo", ["LIVE-auto"]),
                "reviewer_runs": [
                    {
                        "ok": True,
                        "profile": {"id": "r1", "cli": "agy", "model": "m1", "effort": "high"},
                        "payload": {
                            "results": [
                                {"task_id": "LIVE-auto", "verdict": "pass", "summary": "auto ok", "findings": [], "questions": []}
                            ]
                        },
                    }
                ],
            }
        ).encode("utf-8"),
    )
    assert r3.status == 200
    assert r3.body["summary"]["settlements"]["LIVE-auto"]["action"] == "awaiting_human_signoff"
    cat_after_3 = load_project_goal_catalog(app.projects.get("demo").spec)
    assert cat_after_3 is not None and cat_after_3.earned_weight == 4


def test_scorecard_two_layer_guardrail_blocks_goal_tasks_and_optional_validation(tmp_path: Path) -> None:
    bare, _work, _sha = _init_catalog_repo(
        tmp_path,
        {
            "schema_version": 1,
            "version": "v1",
            "groups": [
                {
                    "id": "RESEARCH",
                    "code": "RESEARCH",
                    "name": "Research",
                    "nodes": [
                        {
                            "id": "RESEARCH-02",
                            "code": "RESEARCH-02",
                            "title": "Strategy",
                            "weight": 4,
                            "earned": 0,
                            "tasks": ["RESEARCH-29"],
                        }
                    ],
                }
            ],
        },
    )
    app = ControlPlaneApp(StateDB(tmp_path / "sc.sqlite3"))
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="local/demo",
            repository_slug="local/demo",
            default_branch="main",
            adapter="generic.v1",
            config={"verify": {"repo_path": str(bare), "commands": [{"cmd": ["git", "show", "--check", "HEAD"]}]}, "goal_catalog": {"repo_relpath": "docs/catalog.json"}},
        )
    )
    app.tasks.add_task("demo", TaskSpec(task_id="RESEARCH-34", title="Layer-2 worker dep"))
    app.tasks.add_task("demo", TaskSpec(task_id="RESEARCH-29", title="Layer-1 anchor", depends_on=("RESEARCH-34",)))
    app.tasks.add_task(
        "demo",
        TaskSpec(task_id="OPT-1", title="Optional validation", labels=("scope:optional-validation",)),
    )
    app.tasks.add_task("demo", TaskSpec(task_id="ORPHAN-2", title="Truly unbound active task"))

    cat = load_project_goal_catalog(app.projects.get("demo").spec)
    assert cat is not None
    records = app.tasks.list_tasks("demo")
    rep = compute_goal_alignment(cat, records)
    tasks_dicts = []
    for t in records:
        td = t.to_dict()
        td["context"] = {**(td.get("context") or {}), "goal_alignment": rep["task_alignment"][t.task_id]}
        tasks_dicts.append(td)
    _, _, _, _, unbound = _compute_goal_task_visibility(
        rep["catalog"],
        tasks_dicts,
        {d["task_id"]: d for d in tasks_dicts},
        {},
    )
    assert [t["task_id"] for t in unbound] == ["ORPHAN-2"]


def test_ui_renders_dialog_inline_errors_complete_confirm_and_reopen_for_done(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec(task_id="T-1", title="Completed task"))
    app.tasks.complete_task("demo", "T-1")

    page = app.dispatch("GET", "/ui/projects/demo")
    assert page.status == 200
    html = page.raw_bytes.decode("utf-8")
    assert 'id="new-task-error"' in html
    assert 'id="edit-task-error"' in html
    assert 'id="dlg-complete-task"' in html
    assert 'data-auto-close="0"' in html

    det = app.dispatch("GET", "/ui/api/projects/demo/tasks/T-1/detail")
    assert det.status == 200
    assert 'data-reopen="1"' in det.body["html"]
    assert "重新打开" in det.body["html"]
