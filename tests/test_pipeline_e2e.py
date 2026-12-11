"""End-to-end dual-project tests using async OperationEngine + WorkerPool + HTTP."""

from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

from dcp.cli import main as cli_main
from dcp.core import Authenticator, ProjectSpec, StateDB
from dcp.core.contracts import VerificationResult
from dcp.pipeline import evaluate_gate
from dcp.plugins import default_registry
from dcp.server import ControlPlaneApp, WorkerPool, create_http_server


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def _init_sample_bare_and_work(tmp_path: Path) -> tuple[Path, str, str, str]:
    """Create a bare repo (canonical integration target) plus a dev checkout with buggy & fixed commits."""
    bare = tmp_path / "demo.git"
    work = tmp_path / "dev-work"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    _git(work, "config", "user.email", "dev@example.com")
    _git(work, "config", "user.name", "DCP Test")
    (work / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (work / "test_calc.py").write_text(
        "import unittest\nfrom calc import add\n"
        "class T(unittest.TestCase):\n"
        "    def test_add(self): self.assertEqual(add(2, 3), 5)\n",
        encoding="utf-8",
    )
    _git(work, "add", ".")
    _git(work, "commit", "-m", "initial")
    _git(work, "push", "origin", "main")
    base_sha = _git(work, "rev-parse", "HEAD")

    _git(work, "checkout", "-b", "feat-mul")
    (work / "calc.py").write_text(
        "def add(a, b):\n    return a + b\ndef mul(a, b):\n    return a + b  # BUG\n",
        encoding="utf-8",
    )
    (work / "test_calc.py").write_text(
        "import unittest\nfrom calc import add, mul\n"
        "class T(unittest.TestCase):\n"
        "    def test_add(self): self.assertEqual(add(2, 3), 5)\n"
        "    def test_mul(self): self.assertEqual(mul(2, 3), 6)\n",
        encoding="utf-8",
    )
    _git(work, "add", ".")
    _git(work, "commit", "-m", "add mul (buggy)")
    bad_sha = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "feat-mul")

    (work / "calc.py").write_text(
        "def add(a, b):\n    return a + b\ndef mul(a, b):\n    return a * b\n",
        encoding="utf-8",
    )
    _git(work, "add", ".")
    _git(work, "commit", "-m", "fix mul")
    good_sha = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "feat-mul")
    return bare, base_sha, bad_sha, good_sha


def _drain(app: ControlPlaneApp) -> None:
    pool = WorkerPool(app, concurrency=1)
    while pool.run_once():
        pass


def test_generic_project_zero_code_toml_async_delivery_pipeline(tmp_path: Path) -> None:
    bare_repo, base_sha, bad_sha, good_sha = _init_sample_bare_and_work(tmp_path)
    wake_inbox = tmp_path / "owner-wake.jsonl"

    manifest = tmp_path / "demo-app.toml"
    manifest.write_text(
        f"""
[project]
id = "demo-app"
provider = "local"
repo = "org/demo-app"
default_branch = "main"
adapter = "generic.v1"

[verify]
executor = "local_sandbox"
repo_path = "{bare_repo}"
shared_cache_key = "demo-py"
commands = [
  {{ name = "unit", cmd = ["{sys.executable}", "-m", "unittest", "discover", "-q"] }}
]

[review]
mode = "none"

[merge]
auto_merge = true
strategy = "squash"

[wake]
inbox_path = "{wake_inbox}"
""",
        encoding="utf-8",
    )

    db_path = tmp_path / "dcp.sqlite3"
    assert cli_main(["--db", str(db_path), "project", "register", str(manifest)]) == 0
    app = ControlPlaneApp(StateDB(db_path))

    # 1. Deliver buggy commit -> queued (202) -> Worker runs verify -> fails -> wakes owner -> base untouched
    r_bad = app.dispatch(
        "POST",
        "/v1/projects/demo-app/deliver",
        raw_body=json.dumps(
            {
                "aggregate_key": "pr:1",
                "commit_sha": bad_sha,
                "expected_base_sha": base_sha,
                "owner_target": "agent-session-1",
            }
        ).encode(),
    )
    assert r_bad.status == 202
    _drain(app)
    op_bad = app.ops.get("demo-app", r_bad.body["operation"]["operation_id"])
    assert op_bad.state == "failed"
    assert op_bad.result["delivered"] is False
    assert _git(bare_repo, "rev-parse", "refs/heads/main") == base_sha
    wake_lines = [json.loads(l) for l in wake_inbox.read_text(encoding="utf-8").splitlines()]
    assert len(wake_lines) == 1 and wake_lines[0]["target"] == "agent-session-1"

    # 2. Deliver fixed commit -> queued (202) -> passes -> atomic CAS merges bare main -> wakes owner
    r_good = app.dispatch(
        "POST",
        "/v1/projects/demo-app/deliver",
        raw_body=json.dumps(
            {
                "aggregate_key": "pr:1",
                "commit_sha": good_sha,
                "expected_base_sha": base_sha,
                "owner_target": "agent-session-1",
            }
        ).encode(),
    )
    assert r_good.status == 202
    _drain(app)
    op_good = app.ops.get("demo-app", r_good.body["operation"]["operation_id"])
    assert op_good.state == "succeeded"
    assert op_good.result["delivered"] is True
    new_main = op_good.result["merge"]["new_head_sha"]
    assert _git(bare_repo, "rev-parse", "refs/heads/main") == new_main
    assert new_main != base_sha

    app.workspaces.drain_warm_pool()
    assert app.workspaces.disk_usage_bytes()["ephemeral_runs"] == 0


def test_acme_review_guardrails(tmp_path: Path) -> None:
    reg = default_registry()
    plugin = reg.get("generic.v1")
    spec = ProjectSpec(
        project_id="acme",
        provider="github",
        host="github.com",
        repository_id="R_acme",
        repository_slug="org/acme",
        default_branch="main",
        adapter="generic.v1",
        config={"review": {"mode": "strict_single_gen", "settlement_window_seconds": 60, "optional_review": True}},
    )
    head = "a" * 40
    passed_v = VerificationResult(
        run_id="vr-1",
        project_id="acme",
        aggregate_key="pr:1874",
        commit_sha=head,
        executor="docker_host",
        status="passed",
        steps=(),
        duration_seconds=1.2,
    )

    # Settlement window wait
    d_wait = evaluate_gate(
        spec,
        plugin,
        aggregate_key="pr:1874",
        head_sha=head,
        changed_files=("src/acme/core.py",),
        verification=passed_v,
        review_input={"generations": [{"head_sha": head, "terminal_at": 1000.0}]},
        now=1030.0,
    )
    assert d_wait.status == "waiting"

    # Unresolved P3 blocks merge
    d_p3 = evaluate_gate(
        spec,
        plugin,
        aggregate_key="pr:1874",
        head_sha=head,
        changed_files=("src/acme/core.py",),
        verification=passed_v,
        review_input={
            "generations": [{"head_sha": head, "terminal_at": 1000.0}],
            "findings": [{"id": "f1", "severity": "P3", "resolved": False}],
        },
        now=1200.0,
    )
    assert d_p3.status == "owner_action"

    # Settled + resolved -> ready
    d_ok = evaluate_gate(
        spec,
        plugin,
        aggregate_key="pr:1874",
        head_sha=head,
        changed_files=("src/acme/core.py",),
        verification=passed_v,
        review_input={"generations": [{"head_sha": head, "terminal_at": 1000.0}], "findings": []},
        now=1200.0,
    )
    assert d_ok.status == "ready"


def test_real_http_server_auth_and_webhook_coalescing(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "http.sqlite3")
    auth = Authenticator.from_dict(
        {
            "principals": [
                {
                    "name": "admin",
                    "token_env": "DCP_TEST_ADMIN",
                    "projects": ["*"],
                    "scopes": ["projects:read", "projects:write", "operations:read"],
                }
            ]
        },
        environ={"DCP_TEST_ADMIN": "secret-token-for-http-test-99"},
    )
    secret = "gh-webhook-secret-123"
    app = ControlPlaneApp(db, auth=auth, webhook_secrets={"demo": secret})
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="github",
            host="github.com",
            repository_id="R_demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
        )
    )

    server = create_http_server(app, host="127.0.0.1", port=0)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health") as r:
            assert json.loads(r.read())["status"] == "ok"

        for i in range(10):
            body = json.dumps({"action": "synchronize", "number": 42, "seq": i}).encode()
            sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/projects/demo/webhooks/github",
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Hub-Signature-256": sig,
                    "X-GitHub-Event": "pull_request",
                    "X-GitHub-Delivery": f"deliv-{i}",
                },
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                assert resp.status == 202

        req_status = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/projects/demo/status",
            headers={"Authorization": "Bearer secret-token-for-http-test-99"},
        )
        with urllib.request.urlopen(req_status) as r:
            st = json.loads(r.read())
            assert st["events"]["pending"] == 1
            assert st["events"]["coalesced"] == 0  # folded cleanly into event_dedup without dead rows!
    finally:
        server.shutdown()
        server.server_close()
        t.join(timeout=5)
