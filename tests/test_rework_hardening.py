"""Regression tests for PIPE-56 anti-rework loop hardening."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from dcp.core.db import StateDB
from dcp.core.errors import ConflictError, ValidationError
from dcp.core.projects import ProjectSpec
from dcp.core.tasks import TaskSpec
from dcp.plugins.generic import enforce_merge_wiring_guard
from dcp.server.app import ControlPlaneApp


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "commit.gpgsign", "false")
    return repo


def _commit(repo: Path, files: dict[str, str], msg: str = "commit") -> str:
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _make_app(tmp_path: Path, *, repo_path: Path | None = None, config: dict | None = None) -> ControlPlaneApp:
    db = StateDB(tmp_path / "rework_hardening.sqlite3")
    app = ControlPlaneApp(db, auth=None)
    cfg = {
        "task_display_prefixes": [
            {"label": "domain:pipeline", "prefix": "PIPE"},
            {"label": "domain:core", "prefix": "CORE"},
        ],
        **(config or {}),
    }
    if repo_path is not None:
        cfg["verify"] = {"commands": [{"cmd": ["git", "show", "--check", "HEAD"]}], **(cfg.get("verify") or {}), "repo_path": str(repo_path)}
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config=cfg,
        )
    )
    return app


def _post(app: ControlPlaneApp, path: str, body: dict) -> tuple[int, dict]:
    resp = app.dispatch("POST", path, raw_body=json.dumps(body).encode("utf-8"), headers={})
    return resp.status, resp.body


def _get(app: ControlPlaneApp, path: str) -> tuple[int, dict]:
    resp = app.dispatch("GET", path, raw_body=b"", headers={})
    return resp.status, resp.body


def test_requeue_blocks_pending_rework_arbitration_and_preserves_locked_on_bypass(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    task = app.tasks.add_task(
        "demo",
        TaskSpec(title="Looping task", owned_paths=("src/demo/a.py",), labels=("domain:core",)),
    )
    findings = [
        {"severity": "blocker", "file": "src/demo/a.py", "line": 42, "title": "Missing production wiring", "summary": "Wire into CLI"},
    ]
    app.tasks.update_task_context(
        "demo",
        task.task_id,
        {
            "review_reject_count": 2,
            "last_acceptance_review": {"verdict": "reject", "findings": findings, "summaries": ["Rejected R2"]},
            "rework_arbitration_meta": {"reject_count": 2, "blocker_count": 1, "major_count": 0},
        },
    )
    app.tasks.escalate_task(
        "demo",
        task.task_id,
        reason="连续 2 次未通过独立验收",
        questions=[{"id": "rework_arbitration", "question": "请选择处置方式", "options": []}],
    )

    # Normal requeue is blocked both at service layer and HTTP endpoint.
    with pytest.raises(ConflictError, match="rework_arbitration"):
        app.tasks.requeue_task("demo", task.task_id, note="Try to bypass")

    status, body = _post(app, f"/v1/projects/demo/tasks/{task.task_id}/requeue", {"note": "Try HTTP bypass"})
    assert status == 409
    assert "rework_arbitration" in str(body)

    # Explicit bypass succeeds AND automatically inherits locked_rework_findings + increments lock_rework_rounds.
    status2, body2 = _post(
        app,
        f"/v1/projects/demo/tasks/{task.task_id}/requeue",
        {"note": "Emergency bypass", "allow_bypass_arbitration": True},
    )
    assert status2 == 200
    requeued = body2["task"]
    assert requeued["state"] == "ready"
    assert requeued["context"]["locked_rework_findings"] == findings
    assert requeued["context"]["lock_rework_rounds"] == 1
    assert requeued["context"].get("rework_arbitration_meta") is None

    # Non-arbitration escalated task still requeues normally without bypass flag.
    plain = app.tasks.add_task("demo", TaskSpec(title="Plain escalation", owned_paths=("src/demo/b.py",)))
    app.tasks.escalate_task("demo", plain.task_id, reason="Manual question", questions=[{"id": "q1", "question": "Confirm?"}])
    res = app.tasks.requeue_task("demo", plain.task_id, note="Back to ready")
    assert res.state == "ready"


def test_lock_rework_rounds_and_split_followup_chain_depth(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    t1 = app.tasks.add_task("demo", TaskSpec(title="Root task", owned_paths=("src/demo/core.py",), labels=("domain:core",)))
    finding = {"severity": "major", "file": "src/demo/core.py", "line": 12, "title": "Edge guard", "summary": "Handle empty input"}
    app.tasks.update_task_context(
        "demo",
        t1.task_id,
        {
            "review_reject_count": 2,
            "last_acceptance_review": {"verdict": "reject", "findings": [finding]},
            "rework_arbitration_meta": {"reject_count": 2, "blocker_count": 0, "major_count": 1},
        },
    )
    app.tasks.escalate_task(
        "demo",
        t1.task_id,
        reason="连续 2 次打回",
        questions=[{"id": "rework_arbitration", "question": "Choose"}],
    )

    # 1. lock_rework_checklist increments lock_rework_rounds and sets minimal_scope_lock guidance.
    status, body = _post(
        app,
        f"/v1/projects/demo/tasks/{t1.task_id}/decision",
        {"action": "lock_rework_checklist", "note": "Lock R3"},
    )
    assert status == 200
    assert body["lock_rework_rounds"] == 1
    assert body["task"]["context"]["lock_rework_rounds"] == 1

    ctx_pkt = app.tasks.build_task_context("demo", t1.task_id)
    guidance = ctx_pkt["rework_guidance"]
    assert guidance["minimal_scope_lock_required"] is True
    assert "locked_rework_findings" in guidance["scope_lock_prompt"]
    assert guidance["lock_rework_rounds"] == 1

    # 2. accept_and_split_followup records root_task_id & rework_chain_depth across multi-hop splits.
    app.tasks.escalate_task(
        "demo",
        t1.task_id,
        reason="连续 3 次打回",
        questions=[{"id": "rework_arbitration", "question": "Split"}],
    )
    st_split1, b_split1 = _post(
        app,
        f"/v1/projects/demo/tasks/{t1.task_id}/decision",
        {"action": "accept_and_split_followup", "note": "Split hop 1", "no_consolidate": True},
    )
    assert st_split1 == 200
    f1 = b_split1["followup_task"]
    assert f1["context"]["root_task_id"] == t1.task_id
    assert f1["context"]["rework_chain_depth"] == 1

    # Split hop 2 from f1 -> f2 should keep root_task_id == t1.task_id and increment depth to 2.
    app.tasks.update_task_context(
        "demo",
        f1["task_id"],
        {
            "review_reject_count": 2,
            "last_acceptance_review": {"verdict": "reject", "findings": [finding]},
        },
    )
    app.tasks.escalate_task("demo", f1["task_id"], reason="Child rejected twice")
    st_split2, b_split2 = _post(
        app,
        f"/v1/projects/demo/tasks/{f1['task_id']}/decision",
        {"action": "accept_and_split_followup", "note": "Split hop 2", "no_consolidate": True},
    )
    assert st_split2 == 200
    f2 = b_split2["followup_task"]
    assert f2["context"]["root_task_id"] == t1.task_id
    assert f2["context"]["rework_chain_depth"] == 2

    # Task context surfaces root_task_id and rework_chain_depth on rework.
    app.tasks.update_task_context("demo", f2["task_id"], {"review_reject_count": 1})
    f2_ctx = app.tasks.build_task_context("demo", f2["task_id"])
    assert f2_ctx["rework_guidance"]["root_task_id"] == t1.task_id
    assert f2_ctx["rework_guidance"]["rework_chain_depth"] == 2


def test_enforce_merge_wiring_guard_supports_acceptance_enforce_on_merge(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _commit(repo, {"src/demo/__init__.py": ""}, "init")
    bad_sha = _commit(
        repo,
        {
            "src/demo/orphan_mod.py": "def run():\n    return 1\n",
            "tests/test_orphan.py": "import orphan_mod\n",
        },
        "add unwired module",
    )

    spec_enforced = ProjectSpec(
        project_id="demo",
        provider="local",
        host="localhost",
        repository_id="demo",
        repository_slug="org/demo",
        default_branch="main",
        adapter="generic.v1",
        config={
            "verify": {"repo_path": str(repo)},
            "review": {"post_land": {
                "wiring_guard": {
                    "enforce_on_merge": True,
                    "production_prefixes": ["src/"],
                    "test_prefixes": ["tests/"],
                }
            }},
        },
    )
    with pytest.raises(ValidationError, match="Python wiring guard"):
        enforce_merge_wiring_guard(spec_enforced, merged_commit_sha=bad_sha, changed_files=("src/demo/orphan_mod.py",))

    # Explicit merge.wiring_guard.enabled=False overrides review.post_land.wiring_guard.enforce_on_merge.
    spec_disabled = ProjectSpec(
        project_id="demo",
        provider="local",
        host="localhost",
        repository_id="demo",
        repository_slug="org/demo",
        default_branch="main",
        adapter="generic.v1",
        config={
            "verify": {"repo_path": str(repo)},
            "merge": {"wiring_guard": {"enabled": False}},
            "review": {"post_land": {
                "wiring_guard": {
                    "enabled": True,
                    "enforce_on_merge": True,
                    "production_prefixes": ["src/"],
                }
            }},
        },
    )
    enforce_merge_wiring_guard(spec_disabled, merged_commit_sha=bad_sha, changed_files=("src/demo/orphan_mod.py",))

    # Wired module passes.
    good_sha = _commit(repo, {"src/demo/wired.py": "VAL = 1\n", "src/demo/main.py": "import wired\n"}, "wired")
    enforce_merge_wiring_guard(
        spec_enforced,
        merged_commit_sha=good_sha,
        changed_files=("src/demo/wired.py", "src/demo/main.py"),
    )


def test_guide_and_land_backfill_author_model_without_overwriting(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    base_sha = _commit(repo, {"README.md": "hello\n"}, "init")
    _git(repo, "checkout", "-b", "feat/work")
    head_sha = _commit(repo, {"src/a.py": "x = 1\n"}, "work")
    _git(repo, "checkout", "-b", "feat/work2", base_sha)
    head_sha2 = _commit(repo, {"src/b.py": "y = 1\n"}, "work2")

    app = _make_app(tmp_path, repo_path=repo, config={"merge": {"local_only": True}})
    st_g, body_g = _get(app, "/v1/projects/demo/guide")
    assert st_g == 200
    assert "--author-model" in body_g["commands"]["claim"]
    assert "rework_arbitration" in body_g["markdown"]

    t1 = app.tasks.add_task("demo", TaskSpec(title="Backfill model", owned_paths=("src/a.py",)))
    claimed1 = app.tasks.claim_task("demo", t1.task_id, owner_thread="w1", harness="antigravity")
    assert claimed1.context.get("author_model") is None

    st_land, _ = _post(
        app,
        "/v1/projects/demo/land",
        {
            "commit_sha": head_sha,
            "expected_base_sha": base_sha,
            "task_id": t1.task_id,
            "claim_token": claimed1.claim_token,
            "author_model": "gemini-4-neon-high",
        },
    )
    assert st_land == 202
    assert app.tasks.get("demo", t1.task_id).context["author_model"] == "gemini-4-neon-high"

    # Existing author_model is preserved on land.
    t2 = app.tasks.add_task("demo", TaskSpec(title="Preserve model", owned_paths=("src/b.py",)))
    claimed2 = app.tasks.claim_task(
        "demo", t2.task_id, owner_thread="w2", harness="codex", author_model="gpt-6.2-astra",
    )
    st_land2, _ = _post(
        app,
        "/v1/projects/demo/land",
        {
            "commit_sha": head_sha2,
            "expected_base_sha": base_sha,
            "task_id": t2.task_id,
            "claim_token": claimed2.claim_token,
            "author_model": "other-model",
        },
    )
    assert st_land2 == 202
    assert app.tasks.get("demo", t2.task_id).context["author_model"] == "gpt-6.2-astra"


def test_progress_exposes_rework_metrics_all_time_and_last_7d(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    now = time.time()
    old_ts = now - 10 * 86400

    # 1. Recent first-pass task (rrc=0, 1 commit)
    t_ok = app.tasks.add_task("demo", TaskSpec(title="First pass", owned_paths=("src/a.py",)))
    app.tasks.update_task_context("demo", t_ok.task_id, {"recent_commits": [{"commit_sha": "a" * 40, "landed_at": now - 60}]})

    # 2. Recent heavy-rework task (rrc=3, 4 commits, expanded owned_paths, chain depth 2)
    t_heavy = app.tasks.add_task("demo", TaskSpec(title="Heavy rework", owned_paths=("src/b.py",)))
    app.tasks.update_task_context(
        "demo",
        t_heavy.task_id,
        {
            "review_reject_count": 3,
            "rework_chain_depth": 2,
            "recent_commits": [{"commit_sha": "b" * 40, "landed_at": now - 30}] * 4,
            "edit_history": [{"at": now - 40, "changed_fields": ["owned_paths"], "reason": "Wire entrypoint"}],
        },
    )

    # 3. Old task (>7d ago, rrc=2, 3 commits, no path expansion)
    t_old = app.tasks.add_task("demo", TaskSpec(title="Old rework", owned_paths=("src/c.py",)))
    app.tasks.update_task_context(
        "demo",
        t_old.task_id,
        {
            "review_reject_count": 2,
            "recent_commits": [{"commit_sha": "c" * 40, "landed_at": old_ts}] * 3,
        },
    )

    st, prog = _get(app, "/v1/projects/demo/progress")
    assert st == 200
    rm = prog["rework_metrics"]
    assert rm["all_time"]["active_tasks"] == 3
    assert rm["all_time"]["first_pass_count"] == 1
    assert rm["all_time"]["first_pass_rate"] == 33.3
    assert rm["all_time"]["multi_reject_2plus_count"] == 2
    assert rm["all_time"]["high_reject_3plus_count"] == 1
    assert rm["all_time"]["reworked_tasks"] == 2
    assert rm["all_time"]["rework_path_expansion_count"] == 1
    assert rm["all_time"]["rework_path_expansion_rate"] == 50.0
    assert rm["all_time"]["max_rework_chain_depth"] == 2

    assert rm["last_7d"]["active_tasks"] == 2
    assert rm["last_7d"]["first_pass_count"] == 1
    assert rm["last_7d"]["first_pass_rate"] == 50.0
    assert rm["last_7d"]["high_reject_3plus_count"] == 1
    assert rm["last_7d"]["rework_path_expansion_rate"] == 100.0


def test_cli_flags_for_rework_bypass_and_land_author_model() -> None:
    from dcp.cli.main import build_parser

    parser = build_parser()
    ns_req = parser.parse_args(["task", "requeue", "--project", "demo", "--id", "T-1", "--allow-bypass-arbitration"])
    assert ns_req.allow_bypass_arbitration is True

    ns_req_default = parser.parse_args(["task", "requeue", "--project", "demo", "--id", "T-1"])
    assert ns_req_default.allow_bypass_arbitration is False

    ns_land = parser.parse_args(
        ["land", "--project", "demo", "--commit", "a" * 40, "--task", "T-1", "--author-model", "gemini-4-neon-high"]
    )
    assert ns_land.author_model == "gemini-4-neon-high"

