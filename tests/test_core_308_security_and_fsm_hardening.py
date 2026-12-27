"""Comprehensive regression tests for CORE-308 server security, resilience, and core FSM fixes."""

from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from dcp.core import (
    AuthenticationError,
    Authenticator,
    ConflictError,
    ProjectSpec,
    ReleaseManager,
    StateDB,
    TaskSpec,
    ValidationError,
    verify_github_hmac,
)
from dcp.core.path_glob import matches_globs
from dcp.core.review_policy import _production_path, review_route
from dcp.core.service_presence import has_standalone_worker, live_service, publish_service, worker_presence
from dcp.core.tasks.dispatch import dispatch_workers
from dcp.server import ControlPlaneApp, TrustedProxyConfig, WorkerPool
from dcp.server.lifecycle import ShutdownController
from dcp.server.ui.common import _render_safe_markdown


def _spec(pid: str = "demo", config: dict | None = None) -> ProjectSpec:
    return ProjectSpec(
        project_id=pid,
        provider="local",
        host="localhost",
        repository_id=f"R_{pid}",
        repository_slug=f"org/{pid}",
        default_branch="main",
        adapter="generic.v1",
        config=config or {"verify": {"commands": [{"cmd": ["true"]}]}},
    )


def _auth_for(roles: dict[str, tuple[list[str], list[str]]]) -> tuple[Authenticator, dict[str, dict[str, str]]]:
    principals = []
    env = {}
    headers = {}
    for name, (projects, scopes) in roles.items():
        env_key = f"TOK_{name.upper().replace('-', '_')}"
        secret = f"secret-token-{name}-0123456789"
        principals.append({"name": name, "token_env": env_key, "projects": projects, "scopes": scopes})
        env[env_key] = secret
        headers[name] = {"Authorization": f"Bearer {secret}", "Content-Type": "application/json"}
    return Authenticator.from_dict({"principals": principals}, environ=env), headers


def _post(app: ControlPlaneApp, path: str, body: dict, headers: dict[str, str] | None = None):
    return app.dispatch("POST", path, headers=headers, raw_body=json.dumps(body).encode("utf-8"))


# --- BUG-C1: acceptance/run-state & apply-verdicts scope + author self-approval block ---


def test_bug_c1_acceptance_endpoints_require_review_scope_and_block_author_self_approval(tmp_path: Path) -> None:
    auth, hdrs = _auth_for({
        "coder": (["demo"], ["tasks:read", "tasks:write"]),
        "author": (["demo"], ["tasks:read", "tasks:write", "acceptance:review"]),
        "reviewer": (["demo"], ["tasks:read", "acceptance:review"]),
    })
    app = ControlPlaneApp(StateDB(tmp_path / "c1.sqlite3"), auth=auth)
    app.projects.register(_spec("demo"))
    app.tasks.add_task("demo", TaskSpec(task_id="T-1", title="Authored work"))
    claim_resp = _post(
        app,
        "/v1/projects/demo/tasks/T-1/claim",
        {"owner_thread": "session-xyz", "harness": "codex"},
        hdrs["author"],
    )
    assert claim_resp.status == 200
    assert app.tasks.get("demo", "T-1").context["author_principal"] == "author"
    app.tasks.mark_awaiting_acceptance("demo", "T-1", summary={"commit_sha": "a" * 40})

    run_body = {"status": "running", "run_id": "r1", "task_ids": ["T-1"]}
    verdict_body = {
        "task_ids": ["T-1"],
        "reviewer_runs": [
            {
                "ok": True,
                "profile": {"id": "rev1", "cli": "codex", "model": "m1", "effort": "high"},
                "payload": {"results": [{"task_id": "T-1", "verdict": "pass", "summary": "ok", "findings": []}]},
            },
            {
                "ok": False,
                "profile": {"id": "rev2", "cli": "claude", "model": "m2", "effort": "high"},
                "error_category": "quota_exhausted",
                "error": "rate limit",
            },
        ],
    }

    # Ordinary tasks:write agent is denied 403 on both run-state and apply-verdicts
    assert _post(app, "/v1/projects/demo/acceptance/run-state", run_body, hdrs["coder"]).status == 403
    assert _post(app, "/v1/projects/demo/acceptance/apply-verdicts", verdict_body, hdrs["coder"]).status == 403

    # Author who also holds acceptance:review CANNOT self-approve or poison cooldowns
    r_self = _post(app, "/v1/projects/demo/acceptance/apply-verdicts", verdict_body, hdrs["author"])
    assert r_self.status == 403
    assert app.tasks.get("demo", "T-1").state == "awaiting_acceptance"
    assert app.db.kv_get("demo", "reviewer_cooldowns", "profiles") is None

    # Independent reviewer with acceptance:review succeeds
    assert _post(app, "/v1/projects/demo/acceptance/run-state", run_body, hdrs["reviewer"]).status == 200
    r_ok = _post(app, "/v1/projects/demo/acceptance/apply-verdicts", {**verdict_body, "run_id": "r1"}, hdrs["reviewer"])
    assert r_ok.status == 200, r_ok.body
    assert app.tasks.get("demo", "T-1").state == "done"


# --- BUG-C2: requeue & decision require projects:write for privileged flags or protected gates ---


@pytest.mark.parametrize("gate_key,gate_val", [
    ("human_signoff_pending", {"node_ids": ["N1"]}),
    ("rework_arbitration_meta", {"reject_count": 2}),
    ("patrol_decision_meta", {"finding_id": "f1"}),
    ("locked_rework_findings", [{"finding_id": "f1", "detail": "fix"}]),
])
def test_bug_c2_requeue_and_decision_require_projects_write_on_gates(tmp_path: Path, gate_key: str, gate_val) -> None:
    auth, hdrs = _auth_for({
        "worker": (["demo"], ["tasks:read", "tasks:write"]),
        "operator": (["demo"], ["tasks:read", "tasks:write", "projects:write"]),
    })
    app = ControlPlaneApp(StateDB(tmp_path / "c2.sqlite3"), auth=auth)
    app.projects.register(_spec("demo"))

    # 1. Privileged requeue flags denied for worker even on ungated task
    app.tasks.add_task("demo", TaskSpec(task_id="T-PLAIN", title="Plain"))
    app.tasks.claim_task("demo", "T-PLAIN", owner_thread="w1", harness="codex")
    for flag_body in (
        {"allow_bypass_arbitration": True},
        {"preserve_locked_findings": False},
        {"force_code_rework": True},
    ):
        assert _post(app, "/v1/projects/demo/tasks/T-PLAIN/requeue", flag_body, hdrs["worker"]).status == 403
        assert _post(app, "/ui/api/projects/demo/tasks/T-PLAIN/requeue", flag_body, hdrs["worker"]).status == 403
    # Plain requeue on ungated task still works for worker
    assert _post(app, "/v1/projects/demo/tasks/T-PLAIN/requeue", {}, hdrs["worker"]).status == 200

    # 2. Task carrying protected gate: worker denied on both /requeue and /decision
    app.tasks.add_task("demo", TaskSpec(task_id="T-GATED", title="Gated"))
    app.tasks.escalate_task("demo", "T-GATED", reason="gate check")
    app.tasks.update_task_context("demo", "T-GATED", {gate_key: gate_val})
    assert _post(app, "/v1/projects/demo/tasks/T-GATED/requeue", {}, hdrs["worker"]).status == 403
    assert _post(app, "/ui/api/projects/demo/tasks/T-GATED/requeue", {}, hdrs["worker"]).status == 403
    for action in ("requeue", "approve_and_unblock"):
        assert _post(app, "/v1/projects/demo/tasks/T-GATED/decision", {"action": action}, hdrs["worker"]).status == 403
        assert _post(app, "/ui/api/projects/demo/tasks/T-GATED/decision", {"action": action}, hdrs["worker"]).status == 403
    # Operator with projects:write succeeds
    did = app.tasks.get("demo", "T-GATED").context.get("decision_id")
    dec_body = {"action": "requeue", **({"decision_id": did} if did else {})}
    assert _post(app, "/v1/projects/demo/tasks/T-GATED/decision", dec_body, hdrs["operator"]).status == 200


# --- H-1: /operations blocks deliver, verify, git_backup, flush_wakes ---


@pytest.mark.parametrize("kind", ["deliver", "verify", "git_backup", "flush_wakes"])
def test_h1_submit_op_rejects_privileged_operation_kinds(tmp_path: Path, kind: str) -> None:
    auth, hdrs = _auth_for({"ops": (["demo"], ["operations:write"])})
    app = ControlPlaneApp(StateDB(tmp_path / "h1.sqlite3"), auth=auth)
    app.projects.register(_spec("demo"))
    resp = _post(
        app,
        "/v1/projects/demo/operations",
        {"operation_id": f"op-{kind}", "aggregate_key": "k1", "kind": kind, "payload": {"changed_files": []}},
        hdrs["ops"],
    )
    assert resp.status == 400
    assert kind in resp.body["message"]


# --- H-2: proxy_access Bearer passthrough, custom X-DCP-Proxy-User, webhook exemption ---


def test_h2_proxy_access_bearer_custom_header_and_webhook(tmp_path: Path) -> None:
    proxy_default = TrustedProxyConfig.from_dict({
        "enabled": True,
        "origin": "https://proxy.test",
        "allowed_users": ["alice"],
    })
    # Without auth, loopback Bearer MUST NOT bypass proxy allowlist
    app_no_auth = ControlPlaneApp(StateDB(tmp_path / "h2a.sqlite3"), proxy_access=proxy_default)
    app_no_auth.projects.register(_spec("demo"))
    app_no_auth.webhook_secrets["demo"] = "hook-secret-123"
    r_bypass = app_no_auth.dispatch(
        "GET",
        "/v1/projects",
        headers={"Host": "127.0.0.1:8780", "Authorization": "Bearer arbitrary"},
        client_host="127.0.0.1",
    )
    assert r_bypass.status == 403

    # GitHub webhook POST is exempt from proxy identity header and verified by HMAC
    body = b'{"action":"opened"}'
    sig = "sha256=" + hmac.new(b"hook-secret-123", body, hashlib.sha256).hexdigest()
    r_wh_ok = app_no_auth.dispatch(
        "POST",
        "/v1/projects/demo/webhooks/github",
        headers={"Host": "github.example", "X-Hub-Signature-256": sig},
        raw_body=body,
        client_host="203.0.113.10",
    )
    assert r_wh_ok.status == 202
    r_wh_bad = app_no_auth.dispatch(
        "POST",
        "/v1/projects/demo/webhooks/github",
        headers={"Host": "github.example"},
        raw_body=body,
        client_host="203.0.113.10",
    )
    assert r_wh_bad.status == 401

    # Custom identity_header = X-DCP-Proxy-User works when valid and is stripped on Bearer passthrough
    proxy_custom = TrustedProxyConfig.from_dict({
        "enabled": True,
        "origin": "https://proxy.test",
        "identity_header": "X-DCP-Proxy-User",
        "allowed_users": ["alice"],
    })
    auth, hdrs = _auth_for({"reader": (["demo"], ["projects:read"])})
    app_custom = ControlPlaneApp(StateDB(tmp_path / "h2b.sqlite3"), auth=auth, proxy_access=proxy_custom)
    app_custom.projects.register(_spec("demo"))
    r_proxy_ok = app_custom.dispatch(
        "GET",
        "/",
        headers={"Host": "proxy.test", "X-DCP-Proxy-User": "alice"},
        client_host="127.0.0.1",
    )
    assert r_proxy_ok.status == 200
    # Loopback Bearer passthrough with spoofed X-DCP-Proxy-User must strip header (cannot gain proxy UI/settings bypass)
    r_spoof_patch = app_custom.dispatch(
        "PATCH",
        "/v1/projects/demo",
        headers={
            "Host": "127.0.0.1:8780",
            **hdrs["reader"],
            "X-DCP-Proxy-User": "alice",
        },
        raw_body=json.dumps({"changes": {"patrol.enabled": True}, "expected_updated_at": 1.0}).encode(),
        client_host="127.0.0.1",
    )
    assert r_spoof_patch.status == 403


# --- H-5: auth-before-lookup removes enumeration oracles in ui.py & notify.py ---


def test_h5_auth_before_lookup_prevents_enumeration_oracles(tmp_path: Path) -> None:
    auth, hdrs = _auth_for({
        "proj_a_reader": (["proj-a"], ["tasks:read"]),
        "proj_a_relay": (["proj-a"], ["notify:relay"]),
    })
    app = ControlPlaneApp(StateDB(tmp_path / "h5.sqlite3"), auth=auth)
    app.projects.register(_spec("proj-a"))
    app.projects.register(_spec("proj-b"))

    # UI decision endpoint: unauthenticated -> 401 (never 404 from task lookup)
    r_ui_unauth = _post(app, "/ui/api/projects/proj-a/tasks/NO-SUCH-TASK/decision", {"answers": [{"selected": ["x"]}]})
    assert r_ui_unauth.status == 401
    # Read-only principal -> 403 (never 404)
    r_ui_ro = _post(
        app, "/ui/api/projects/proj-a/tasks/NO-SUCH-TASK/decision", {"answers": [{"selected": ["x"]}]}, hdrs["proj_a_reader"],
    )
    assert r_ui_ro.status == 403

    # Notify settle/reconcile: unauthenticated -> 401, wrong scope -> 403 (never 404)
    for action in ("settle", "reconcile"):
        assert _post(app, f"/v1/operator-notifications/missing-id/{action}", {"outcome": "failed"}).status == 401
        assert _post(
            app, f"/v1/operator-notifications/missing-id/{action}", {"outcome": "failed"}, hdrs["proj_a_reader"],
        ).status == 403

    # Notify list/health: unauthorized existing project AND nonexistent project BOTH return 403
    for path in ("/v1/operator-notifications", "/v1/operator-notifications/health"):
        r_exist = app.dispatch("GET", path, query={"project_id": "proj-b"}, headers=hdrs["proj_a_reader"])
        r_missing = app.dispatch("GET", path, query={"project_id": "does-not-exist"}, headers=hdrs["proj_a_reader"])
        assert r_exist.status == 403
        assert r_missing.status == 403


# --- M-5 / M-6 / L-1 ---


def test_m5_m6_l1_compound_visibility_project_patch_and_unified_webhook_401(tmp_path: Path) -> None:
    auth, hdrs = _auth_for({
        "proj_only": (["demo"], ["projects:read"]),
        "full_read": (["demo"], ["projects:read", "tasks:read"]),
        "writer": (["demo"], ["projects:read", "projects:write"]),
    })
    app = ControlPlaneApp(StateDB(tmp_path / "m56l1.sqlite3"), auth=auth)
    app.projects.register(_spec("demo", {"compound": {"enabled": True}}))
    app.tasks.add_task(
        "demo",
        TaskSpec(task_id="GOV-1", title="Governance item", context={"compound_governance": True}),
    )

    # M-5: projects:read without tasks:read hides open_governance_items
    for path in ("/v1/compound/overview", "/ui/api/compound/overview"):
        r_hidden = app.dispatch("GET", path, headers=hdrs["proj_only"])
        assert r_hidden.status == 200
        assert r_hidden.body["projects"][0]["open_governance_items"] == []
        r_shown = app.dispatch("GET", path, headers=hdrs["full_read"])
        assert r_shown.status == 200
        assert [it["task_id"] for it in r_shown.body["projects"][0]["open_governance_items"]] == ["GOV-1"]

    # M-6: full ProjectSpec PATCH with Origin/Referer and Bearer projects:write succeeds
    spec_dict = app.projects.get("demo").spec.to_dict()
    spec_dict["default_branch"] = "trunk"
    r_patch = app.dispatch(
        "PATCH",
        "/v1/projects/demo",
        headers={**hdrs["writer"], "Host": "api.test", "Origin": "https://api.test", "Referer": "https://api.test/admin"},
        raw_body=json.dumps(spec_dict).encode("utf-8"),
    )
    assert r_patch.status == 200, r_patch.body
    assert app.projects.get("demo").spec.default_branch == "trunk"

    # L-1: unified 401 message whether secret is unconfigured, header missing/malformed, or signature invalid
    r_unconf = app.dispatch("POST", "/v1/projects/demo/webhooks/github", raw_body=b"{}")
    app.webhook_secrets["demo"] = "real-secret"
    r_missing_sig = app.dispatch("POST", "/v1/projects/demo/webhooks/github", raw_body=b"{}")
    r_bad_fmt = app.dispatch(
        "POST", "/v1/projects/demo/webhooks/github", headers={"X-Hub-Signature-256": "md5=abc"}, raw_body=b"{}",
    )
    r_bad_sig = app.dispatch(
        "POST", "/v1/projects/demo/webhooks/github", headers={"X-Hub-Signature-256": "sha256=" + "0" * 64}, raw_body=b"{}",
    )
    assert {r.status for r in (r_unconf, r_missing_sig, r_bad_fmt, r_bad_sig)} == {401}
    assert {r.body["message"] for r in (r_unconf, r_missing_sig, r_bad_fmt, r_bad_sig)} == {"webhook authentication failed"}
    with pytest.raises(AuthenticationError, match="^webhook authentication failed$"):
        verify_github_hmac(b"{}", None, "real-secret")


# --- H-3: deeply nested markdown blockquotes do not cause RecursionError ---


def test_h3_render_safe_markdown_caps_blockquote_depth() -> None:
    payload = ">" * 1000 + " <script>alert(1)</script>"
    rendered = _render_safe_markdown(payload)
    assert rendered.count("<blockquote ") == 12
    assert "<script>" not in rendered
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered


# --- H-4: non-finite floats and bools rejected across endpoints and core methods ---


def test_h4_non_finite_and_bool_numeric_inputs_rejected(tmp_path: Path) -> None:
    app = ControlPlaneApp(StateDB(tmp_path / "h4.sqlite3"))
    app.projects.register(_spec("demo"))
    app.tasks.add_task("demo", TaskSpec(task_id="T-1", title="Check"))
    app.tasks.escalate_task("demo", "T-1", reason="wait")

    for bad in ("nan", "inf", "-inf", True, False):
        assert _post(app, "/v1/maintenance/prune", {"older_than_seconds": bad}).status == 400
        assert _post(app, "/v1/runners/claim", {"lease_seconds": bad}).status == 400
        assert _post(
            app, "/v1/runners/heartbeat", {"project_id": "demo", "operation_id": "op1", "claim_token": "ct", "lease_seconds": bad},
        ).status == 400
        assert _post(
            app, "/v1/projects/demo/acceptance/run-state", {"status": "running", "task_ids": ["T-1"], "ttl_sec": bad},
        ).status == 400
        assert _post(
            app, "/v1/projects/demo/acceptance/run-state", {"status": "running", "task_ids": ["T-1"], "started_at": bad},
        ).status == 400
        assert _post(
            app, "/v1/projects/demo/tasks/T-1/decision", {"action": "requeue", "expected_updated_at": bad},
        ).status == 400
        assert _post(
            app, "/v1/projects/demo/tasks/T-1/complete", {"expected_updated_at": bad},
        ).status == 400

    # Range check > 3600 on runner lease_seconds
    assert _post(app, "/v1/runners/claim", {"lease_seconds": 3601}).status == 400
    assert _post(
        app, "/v1/runners/heartbeat", {"project_id": "demo", "operation_id": "op1", "claim_token": "ct", "lease_seconds": 3601},
    ).status == 400

    # Core direct methods reject nan / inf / bool
    for bad_core in (float("nan"), float("inf"), True):
        with pytest.raises(ValidationError):
            app.tasks.complete_task("demo", "T-1", expected_updated_at=bad_core)
        with pytest.raises(ValidationError):
            app.tasks.submit_decision("demo", "T-1", action="requeue", expected_updated_at=bad_core)


# --- M-1: worker catalog governance diff uses `git -C` + timeout=30 ---


def test_m1_worker_catalog_diff_uses_git_dash_c_and_handles_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "work-repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True, capture_output=True)
    (repo / "catalog.json").write_text('{"version": 1, "groups": []}\n', encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "base"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "checkout", "-b", "feat"], check=True, capture_output=True)
    (repo / "catalog.json").write_text('{"version": 1, "groups": [{"id": "g1"}]}\n', encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "change catalog"], check=True, capture_output=True)
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

    app = ControlPlaneApp(StateDB(tmp_path / "m1.sqlite3"))
    app.projects.register(_spec("demo", {
        "verify": {"repo_path": str(repo), "commands": [{"cmd": ["true"]}]},
        "goal_catalog": {"repo_relpath": "catalog.json", "repo_path": str(repo), "require_explicit_catalog_accept": True},
    }))
    op, _ = app.ops.submit(
        project_id="demo",
        operation_id="deliver-m1",
        aggregate_key="branch:main",
        kind="deliver",
        payload={"commit_sha": head, "target_branch": "main", "changed_files": []},
        authority={"principal": "local"},
    )
    claimed = app.ops.claim_next(worker_id="w1")
    assert claimed is not None and claimed.operation_id == op.operation_id
    from dcp.server.worker import _execute_operation

    # 1. Real `git -C` works against a non-bare working checkout (unlike `--git-dir`) and catches catalog edits
    outcome_real, _, err_real = _execute_operation(app, claimed, threading.Event(), {})
    assert outcome_real == "failed"
    assert "catalog governance reason required" in (err_real or "")

    # 2. TimeoutExpired on `git -C ... diff --quiet` with timeout=30 returns a clean failed result
    captured_cmds: list[tuple[list[str], object]] = []
    real_run = subprocess.run

    def spying_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and "diff" in cmd and "--quiet" in cmd:
            captured_cmds.append((cmd, kwargs.get("timeout")))
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=30)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spying_run)
    outcome, _, err = _execute_operation(app, claimed, threading.Event(), {})
    assert outcome == "failed"
    assert "timed out" in (err or "")
    base_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "main"], check=True, capture_output=True, text=True).stdout.strip()
    assert captured_cmds == [([
        "git", "-C", str(repo), "diff", "--quiet", "--no-renames", "--ignore-submodules=none",
        base_sha, head, "--", ":(literal)catalog.json",
    ], 30)]


# --- M-2: ReviewedTask.apply_pass needs_signoff is atomic with check_rework_snapshot ---


def test_m2_apply_pass_needs_signoff_checks_snapshot_atomically(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = ControlPlaneApp(StateDB(tmp_path / "m2.sqlite3"))
    app.projects.register(_spec("demo", {"review": {"post_land": {"manual_acceptance_tasks": ["T-1"]}}}))
    app.tasks.add_task("demo", TaskSpec(task_id="T-1", title="Manual task"))
    app.tasks.mark_awaiting_acceptance("demo", "T-1", summary={"commit_sha": "a" * 40})

    from dcp.server.services import reviewed_task as rt_mod

    orig_sha = rt_mod.sha256_json
    mutated = {"done": False}

    def mutate_before_tx(value):
        if not mutated["done"]:
            mutated["done"] = True
            app.tasks.update_task_context("demo", "T-1", {"spec_rev": 999})
        return orig_sha(value)

    monkeypatch.setattr(rt_mod, "sha256_json", mutate_before_tx)
    resp = _post(app, "/v1/projects/demo/acceptance/apply-verdicts", {
        "merged": {
            "reviewers": [{"id": "r1", "ok": True}],
            "results": {"T-1": {"verdict": "pass", "summaries": ["looks good"], "findings": []}},
        }
    })
    assert resp.status == 409
    after = app.tasks.get("demo", "T-1")
    assert after.state == "awaiting_acceptance"
    assert "last_acceptance_review" not in after.context


# --- M-3: _interrupt_deliveries resilient + ShutdownController.shutdown always closes workspaces & db ---


def test_m3_interrupt_deliveries_and_shutdown_cleanup_on_errors(tmp_path: Path) -> None:
    app = ControlPlaneApp(StateDB(tmp_path / "m3.sqlite3"))
    pool = WorkerPool(app, concurrency=1)
    c1, c2 = threading.Event(), threading.Event()
    calls: list[str] = []

    def flaky_finish(pid, oid, ct, **kw):
        calls.append(oid)
        if oid == "op-1":
            raise RuntimeError("db locked")
        return SimpleNamespace(project_id=pid, operation_id=oid, error="shutdown_deadline_expired")

    app.ops.finish = flaky_finish  # type: ignore[assignment]
    op1 = SimpleNamespace(project_id="demo", operation_id="op-1", claim_token="t1")
    op2 = SimpleNamespace(project_id="demo", operation_id="op-2", claim_token="t2")
    pool._interrupt_deliveries([(op1, c1), (op2, c2)])
    assert calls == ["op-1", "op-2"]
    assert c1.is_set() and c2.is_set()

    # ShutdownController.shutdown runs workspaces.close and db.close even if drain raises
    ctrl = ShutdownController()
    closed: list[str] = []

    class BoomPool:
        def join(self, timeout):
            raise RuntimeError("drain crashed")

    fake_app = SimpleNamespace(
        shadow_reviews=SimpleNamespace(stop=lambda timeout=0: None),
        workspaces=SimpleNamespace(close=lambda: closed.append("workspaces")),
        db=SimpleNamespace(close=lambda: closed.append("db")),
    )
    with pytest.raises(RuntimeError, match="drain crashed"):
        ctrl.shutdown(fake_app, pool=BoomPool(), timeout=2.0)
    assert closed == ["workspaces", "db"]


# --- M-4: maintenance discards pid from _github_sync_in_flight on start_background RuntimeError ---


def test_m4_maintenance_discards_in_flight_on_runtime_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = ControlPlaneApp(StateDB(tmp_path / "m4.sqlite3"))
    app.projects.register(_spec("demo", {"github_sync": {"enabled": True, "poll_interval_seconds": 1}}))
    pool = WorkerPool(app, concurrency=1)
    pool._started_at = 0.0
    monkeypatch.setattr(app.github, "can_background_poll", lambda min_remaining=100: True)
    monkeypatch.setattr(app.lifecycle, "start_background", lambda name, fn: (_ for _ in ()).throw(RuntimeError("no threads")))
    pool._maybe_trigger_github_sync(now=100.0)
    assert "demo" not in pool._github_sync_in_flight


# --- Core-H1: dispatch_workers keeps owner_gen stable when updating owner_thread to session_id ---


def test_core_h1_dispatch_workers_preserves_owner_gen_on_session_id_update(tmp_path: Path) -> None:
    app = ControlPlaneApp(StateDB(tmp_path / "ch1.sqlite3"))
    app.projects.register(_spec("demo"))
    app.tasks.add_task("demo", TaskSpec(task_id="T-1", title="Dispatch", owned_paths=("src/a.py",)))
    observed_gen: list[int] = []

    class FakeRunner:
        def run(self, **kwargs):
            observed_gen.append(app.tasks.get("demo", "T-1").context["owner_gen"])
            return {"ok": True, "session_id": "sess-real-42"}

    host = SimpleNamespace(name="codex", headless_run=FakeRunner())
    from dcp.cli.client import _LocalAppClient

    results = dispatch_workers(
        app.tasks, "demo", host, [app.tasks.get("demo", "T-1")],
        request=_LocalAppClient(app).request, workdir=tmp_path, timeout_sec=10, max_concurrent=1,
    )
    assert len(results) == 1 and results[0]["owner_thread"] == "sess-real-42"
    after = app.tasks.get("demo", "T-1")
    assert after.owner_thread == "sess-real-42"
    assert after.context["last_owner_thread"] == "sess-real-42"
    assert after.context["owner_gen"] == observed_gen[0]


# --- Core-H2: _demote_unsatisfied_ready_tasks skips delivery_fence & merged_pending_settlement ---


def test_core_h2_demote_skips_fenced_and_pending_settlement_ready_tasks(tmp_path: Path) -> None:
    app = ControlPlaneApp(StateDB(tmp_path / "ch2.sqlite3"))
    app.projects.register(_spec("demo"))
    app.tasks.add_task("demo", TaskSpec(task_id="UP", title="Upstream"))
    for tid in ("PLAIN", "FENCED", "MERGED"):
        app.tasks.add_task("demo", TaskSpec(task_id=tid, title=tid, depends_on=("UP",)))
        with app.db.write() as conn:
            conn.execute("UPDATE tasks SET state='ready' WHERE project_id='demo' AND task_id=?", (tid,))
    app.tasks.update_task_context("demo", "FENCED", {"delivery_fence": {"operation_id": "op1", "expires_at": time.time() + 600}})
    app.tasks.update_task_context("demo", "MERGED", {"merged_pending_settlement": {"operation_id": "op2"}})

    res = app.tasks.sync_dependency_states("demo")
    assert res["demoted_to_pending"] == ["PLAIN"]
    assert app.tasks.get("demo", "PLAIN").state == "pending"
    assert app.tasks.get("demo", "FENCED").state == "ready"
    assert app.tasks.get("demo", "MERGED").state == "ready"


# --- Core-M1: path_glob '.' and './' match any non-empty relative path ---


def test_core_m1_path_glob_dot_matches_relative_paths() -> None:
    for pat in (".", "./"):
        assert matches_globs("README.md", [pat])
        assert matches_globs("src/core/app.py", [pat])
        assert not matches_globs("", [pat])
        assert not matches_globs("/etc/passwd", [pat])
        assert not matches_globs("../escape.py", [pat])
    assert not matches_globs("docs/a.md", [".", "!docs/**"])
    assert matches_globs("src/a.py", [".", "!docs/**"])


# --- Core-M2: review_policy segment-boundary prefix matching ---


def test_core_m2_review_policy_prefix_segment_boundaries() -> None:
    cfg = {"high_impact_path_prefixes": ["src/core", "ops/"]}
    assert _production_path(cfg, "src/core")
    assert _production_path(cfg, "src/core/db.py")
    assert not _production_path(cfg, "src/core2/db.py")
    assert _production_path(cfg, "ops/run.sh")
    assert not _production_path(cfg, "ops_backup/run.sh")

    route_cfg = {
        "profile_routing_rules": [
            {"profile": "exempt", "match_path_prefixes": ["docs"], "require_non_code": True},
        ]
    }
    assert review_route(route_cfg, ["docs/guide.md"], {})[0] == "exempt"
    assert review_route(route_cfg, ["docs_secret/guide.md"], {})[0] == "code_strict"


# --- Core-M3: ReleaseManager.activate forwards allow_rollback to _check_cas_unlocked ---


def test_core_m3_release_activate_forwards_allow_rollback(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "app.py").write_text("v1\n", encoding="utf-8")
    mgr = ReleaseManager(tmp_path / "releases")
    staged = mgr.stage(src, version="1.0", commit_sha="a" * 40)
    with pytest.raises(ConflictError):
        mgr.activate(
            staged.slot,
            expected_current_sha="b" * 40,
            allow_rollback=False,
            generation=staged.generation,
            commit_sha=staged.commit_sha,
            digest=staged.digest,
        )
    activated = mgr.activate(
        staged.slot,
        expected_current_sha="b" * 40,
        allow_rollback=True,
        generation=staged.generation,
        commit_sha=staged.commit_sha,
        digest=staged.digest,
    )
    assert activated.slot == staged.slot


# --- Core-M4: rekey_local_task rewrites consolidated_into and consolidated_children ---


def test_core_m4_rekey_rewrites_consolidation_links(tmp_path: Path) -> None:
    app = ControlPlaneApp(StateDB(tmp_path / "cm4.sqlite3"))
    app.projects.register(_spec("demo"))
    app.tasks.add_task("demo", TaskSpec(task_id="T-1", title="Child 1"))
    app.tasks.add_task("demo", TaskSpec(task_id="T-2", title="Child 2"))
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="T-3",
            title="Umbrella",
            context={"consolidated_children": [{"task_id": "T-1", "title": "Child 1"}, "T-2"]},
        ),
    )
    app.tasks.block_task("demo", "T-1", reason="consolidated_into:T-3")
    app.tasks.update_task_context("demo", "T-1", {"consolidated_into": "T-3"})
    app.tasks.block_task("demo", "T-2", reason="consolidated_into:T-3")
    app.tasks.update_task_context("demo", "T-2", {"consolidated_into": "T-3"})

    # Rekey umbrella T-3 -> CORE-3
    app.tasks.rekey_local_task("demo", "T-3", "CORE-3")
    c1 = app.tasks.get("demo", "T-1")
    c2 = app.tasks.get("demo", "T-2")
    assert c1.context["consolidated_into"] == "CORE-3"
    assert c1.blocked_reason == "consolidated_into:CORE-3"
    assert c2.context["consolidated_into"] == "CORE-3"

    # Rekey both dict child (T-1 -> CORE-1) and string child (T-2 -> CORE-2)
    app.tasks.rekey_local_task("demo", "T-1", "CORE-1")
    app.tasks.rekey_local_task("demo", "T-2", "CORE-2")
    umb = app.tasks.get("demo", "CORE-3")
    assert umb.context["consolidated_children"] == [{"task_id": "CORE-1", "title": "Child 1"}, "CORE-2"]


# --- Core-M5: expire_task_leases reaps expired verifying tasks unless fenced ---


def test_core_m5_expire_task_leases_includes_verifying(tmp_path: Path) -> None:
    app = ControlPlaneApp(StateDB(tmp_path / "cm5.sqlite3"))
    app.projects.register(_spec("demo"))
    app.tasks.add_task("demo", TaskSpec(task_id="V-1", title="Verifying unfenced", owned_paths=("src/v1.py",)))
    app.tasks.add_task("demo", TaskSpec(task_id="V-2", title="Verifying fenced", owned_paths=("src/v2.py",)))
    app.tasks.claim_task("demo", "V-1", owner_thread="w1", harness="codex", lease_seconds=60, now=100.0)
    app.tasks.claim_task("demo", "V-2", owner_thread="w2", harness="codex", lease_seconds=60, now=100.0)
    app.tasks.update_task_context("demo", "V-2", {"delivery_fence": {"operation_id": "op-v2", "expires_at": 300.0}})
    with app.db.write() as conn:
        conn.execute("UPDATE tasks SET state='verifying' WHERE project_id='demo' AND task_id IN ('V-1', 'V-2')")

    expired = app.tasks.expire_task_leases(project_id="demo", now=200.0)
    assert [e["task_id"] for e in expired] == ["V-1"]
    assert app.tasks.get("demo", "V-1").state == "ready"
    assert app.tasks.get("demo", "V-2").state == "verifying"


# --- Core-M6: set_evidence_wait & sync_state notify path release waiters ---


def test_core_m6_path_lease_deletions_notify_waiters(tmp_path: Path) -> None:
    app = ControlPlaneApp(StateDB(tmp_path / "cm6.sqlite3"))
    app.projects.register(_spec("demo"))
    app.tasks.add_task("demo", TaskSpec(task_id="HOLD", title="Holder", owned_paths=("src/mod",)))
    app.tasks.add_task("demo", TaskSpec(task_id="WAIT", title="Waiter", owned_paths=("src/mod",)))
    app.tasks.claim_task("demo", "HOLD", owner_thread="w1", harness="codex")
    app.coordination.request_release("demo", target_task_id="HOLD", from_task_id="WAIT", requested_paths=["src/mod"])
    # Mark HOLD awaiting_acceptance while keeping a path lease row, then call set_evidence_wait
    app.tasks.mark_awaiting_acceptance("demo", "HOLD", summary={"commit_sha": "a" * 40})
    # Re-insert a waiter + path lease to isolate set_evidence_wait notification directly
    with app.db.write() as conn:
        conn.execute("DELETE FROM task_messages")
        conn.execute(
            "INSERT INTO path_leases(project_id, path_prefix, task_id, owner_thread, acquired_at) VALUES (?, ?, ?, ?, ?)",
            ("demo", "src/mod", "HOLD", "w1", 100.0),
        )
    app.coordination.request_release("demo", target_task_id="HOLD", from_task_id="WAIT", requested_paths=["src/mod"])
    app.tasks.set_evidence_wait("demo", "HOLD", reason="wait runtime")
    inbox = app.coordination.list_inbox("demo", task_id="WAIT")
    assert any(m["kind"] == "paths_released" for m in inbox)

    # Also verify external sync close in sync_state.py notifies waiters
    app.tasks.add_task("demo", TaskSpec(task_id="gh-7", title="Issue 7", owned_paths=("src/gh",)))
    claimed_gh = app.tasks.claim_task("demo", "gh-7", owner_thread="w2", harness="codex")
    app.tasks.add_task("demo", TaskSpec(task_id="WAIT2", title="Waiter 2", owned_paths=("src/gh",)))
    app.coordination.request_release("demo", target_task_id="gh-7", from_task_id="WAIT2", requested_paths=["src/gh"])
    _, action = app.tasks.reconcile_external_close(
        "demo",
        "gh-7",
        expected_state="claimed",
        expected_claim_token=claimed_gh.claim_token,
        summary={"closed_externally_on_github": True},
    )
    assert action == "completed"
    inbox2 = app.coordination.list_inbox("demo", task_id="WAIT2")
    assert any(m["kind"] == "paths_released" for m in inbox2)


# --- Core-M7: expire_event_leases coalesces stale running events when newer pending sibling exists ---


def test_core_m7_expire_event_leases_coalesces_superseded_running_events(tmp_path: Path) -> None:
    app = ControlPlaneApp(StateDB(tmp_path / "cm7.sqlite3"))
    app.projects.register(_spec("demo"))
    app.inbox.enqueue(
        project_id="demo", event_id="ev-1", aggregate_key="pr:1", coalesce_key="ck:1", payload={"v": 1}, now=100.0,
    )
    claimed = app.inbox.claim_next(project_id="demo", lease_seconds=30.0, now=100.0)
    assert claimed is not None and claimed.event_id == "ev-1"
    # Newer pending event arrives with same coalesce_key while ev-1 is running
    app.inbox.enqueue(
        project_id="demo", event_id="ev-2", aggregate_key="pr:1", coalesce_key="ck:1", payload={"v": 2}, now=110.0,
    )
    # Independent running event with no newer sibling should still return to pending
    app.inbox.enqueue(
        project_id="demo", event_id="ev-solo", aggregate_key="pr:2", coalesce_key="ck:2", payload={"v": 1}, now=100.0,
    )
    solo = app.inbox.claim_next(project_id="demo", lease_seconds=30.0, now=100.0)
    assert solo is not None and solo.event_id == "ev-solo"

    recovered = app.inbox.expire_event_leases(now=200.0)
    assert recovered == 2
    with app.db.read() as conn:
        states = dict(conn.execute("SELECT event_id, state FROM events WHERE project_id='demo'").fetchall())
    assert states == {"ev-1": "coalesced", "ev-2": "pending", "ev-solo": "pending"}


# --- Core-M8: service_presence atomic replace & dead worker lock cleanup ---


def test_core_m8_service_presence_atomic_publish_and_dead_worker_cleanup(tmp_path: Path) -> None:
    db = tmp_path / "state.sqlite3"
    stop = threading.Event()
    errors: list[Exception] = []

    def reader() -> None:
        while not stop.is_set():
            try:
                info = live_service(db)
                assert info == {} or ("pid" in info and "url" in info), info
            except Exception as exc:
                errors.append(exc)

    th = threading.Thread(target=reader, daemon=True)
    th.start()
    try:
        for idx in range(40):
            payload = {"pid": 1000 + idx, "url": f"http://127.0.0.1:{8000 + idx}"}
            with publish_service(db, payload):
                assert live_service(db) == payload
                assert (tmp_path / "state.sqlite3.service.lock").exists()
                assert (tmp_path / "state.sqlite3.service").exists()
    finally:
        stop.set()
        th.join(timeout=5)
    assert not errors
    assert live_service(db) == {}

    # Abandoned dead worker lock files are cleaned up without touching live worker locks
    stale1 = tmp_path / "state.sqlite3.worker.99999.dead1.lock"
    stale2 = tmp_path / "state.sqlite3.worker.99998.dead2.lock"
    stale1.touch()
    stale2.touch()
    with worker_presence(db):
        assert has_standalone_worker(db) is True
        assert not stale1.exists()
        assert not stale2.exists()
        assert len(list(tmp_path.glob("state.sqlite3.worker.*.lock"))) == 1
    assert has_standalone_worker(db) is False
    assert list(tmp_path.glob("state.sqlite3.worker.*.lock")) == []
