"""Tests for PIPE-42: generic acceptance label inheritance/bucketing and AcceptanceVerifier wiring."""

from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess
from typing import Any

import pytest

from dcp.cli import main as cli_main
from dcp.cli.client import _LocalAppClient
from dcp.core.db import StateDB
from dcp.core.projects import ProjectSpec
from dcp.core.tasks import TaskSpec
from dcp.executors.acceptance_reviewer import (
    ReviewerProfile,
    _task_semantic_bucket,
    acceptance_batch_policy,
    build_batch_acceptance_prompt,
    plan_review_cohorts,
    run_per_task_reviewers_parallel,
)
from dcp.plugins import PluginRegistry, build_generic_plugin, default_registry
from dcp.plugins.protocol import ProjectPlugin
from dcp.server.app import ControlPlaneApp

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_project_app(
    tmp_path: Path,
    *,
    config: dict[str, Any] | None = None,
    adapter: str = "generic.v1",
    plugins: PluginRegistry | None = None,
) -> ControlPlaneApp:
    db = StateDB(tmp_path / "pipe42.sqlite3")
    app = ControlPlaneApp(db, plugins=plugins)
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter=adapter,
            config=dict(config or {}),
        )
    )
    return app


def _init_git_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True)
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    return repo, head


# ---------------------------------------------------------------------------
# 1. Zero hardcoded layer: / acme literals in acceptance router & reviewer
# ---------------------------------------------------------------------------


def test_acceptance_modules_have_no_layer_or_acme_hardcoding() -> None:
    targets = (
        REPO_ROOT / "src" / "dcp" / "server" / "routers" / "acceptance.py",
        REPO_ROOT / "src" / "dcp" / "executors" / "acceptance_reviewer.py",
    )
    for path in targets:
        text = path.read_text(encoding="utf-8").lower()
        assert "acme" not in text, f"unexpected 'acme' literal in {path}"
        assert "layer:" not in text, f"unexpected hardcoded 'layer:' literal in {path}"


# ---------------------------------------------------------------------------
# 2. Proposal label inheritance via task_display_prefixes & inherit_label_prefixes
# ---------------------------------------------------------------------------


def test_proposal_inheritance_uses_task_display_prefixes_and_default_domain_prefix(tmp_path: Path) -> None:
    app = _make_project_app(
        tmp_path,
        config={
            "task_display_prefixes": [
                {"label": "service:billing", "prefix": "BILL"},
                {"label": "layer:L7-runtime", "prefix": "OPS"},
            ],
        },
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            "BILL-1",
            "Billing task",
            labels=(
                "service:billing",
                "layer:L7-runtime",
                "domain:payments",
                "layer:undeclared",
                "service:undeclared",
                "env:prod",
                "plain-tag",
            ),
        ),
    )

    ids = app._auto_enqueue_acceptance_proposals(
        "demo",
        [{"title": "Fix idempotency key leak", "detail": "Add unique index.", "severity": "P1", "source_task_id": "BILL-1"}],
        reviewed_ids=("BILL-1",),
        now=100.0,
    )
    assert len(ids) == 1
    created = app.tasks.get("demo", ids[0])
    assert created.context["labels"] == [
        "review:out-of-scope",
        "service:billing",
        "layer:L7-runtime",
        "domain:payments",
    ]


def test_proposal_inheritance_respects_custom_and_empty_inherit_label_prefixes(tmp_path: Path) -> None:
    pol_default = acceptance_batch_policy({})
    assert pol_default["inherit_label_prefixes"] == ["domain:"]
    assert pol_default["semantic_bucket_prefixes"] == []

    # Custom inherit_label_prefixes overrides default ("domain:",) while keeping task_display_prefixes categories
    app_custom = _make_project_app(
        tmp_path / "custom",
        config={
            "task_display_prefixes": [{"label": "area:platform", "prefix": "PLAT"}],
            "review": {"post_land": {"inherit_label_prefixes": ["service:", "module:"]}},
        },
    )
    app_custom.tasks.add_task(
        "demo",
        TaskSpec(
            "PLAT-1",
            "Auth service",
            labels=(
                "area:platform",
                "Service:Billing",
                "module:auth",
                "service:",
                "domain:not-inherited",
                "layer:not-inherited",
                "env:mac",
            ),
        ),
    )
    ids = app_custom._auto_enqueue_acceptance_proposals(
        "demo",
        [{"title": "Tighten token TTL", "severity": "P0", "source_task_id": "PLAT-1"}],
        reviewed_ids=("PLAT-1",),
        now=100.0,
    )
    assert len(ids) == 1
    assert app_custom.tasks.get("demo", ids[0]).context["labels"] == [
        "review:out-of-scope",
        "area:platform",
        "Service:Billing",
        "module:auth",
    ]

    # Explicit empty list disables prefix inheritance; only exact task_display_prefixes categories remain
    pol_empty = acceptance_batch_policy({"review": {"post_land": {"inherit_label_prefixes": []}}})
    assert pol_empty["inherit_label_prefixes"] == []

    app_empty = _make_project_app(
        tmp_path / "empty",
        config={
            "task_display_prefixes": [{"label": "module:auth", "prefix": "AUTH"}],
            "review": {"post_land": {"inherit_label_prefixes": []}},
        },
    )
    app_empty.tasks.add_task(
        "demo",
        TaskSpec("AUTH-1", "Login", labels=("module:auth", "domain:security", "service:billing")),
    )
    ids_empty = app_empty._auto_enqueue_acceptance_proposals(
        "demo",
        [{"title": "Reject expired JWT", "severity": "P1", "source_task_id": "AUTH-1"}],
        reviewed_ids=("AUTH-1",),
        now=100.0,
    )
    assert len(ids_empty) == 1
    assert app_empty.tasks.get("demo", ids_empty[0]).context["labels"] == [
        "review:out-of-scope",
        "module:auth",
    ]


# ---------------------------------------------------------------------------
# 3. Generic semantic bucketing & cohort planning
# ---------------------------------------------------------------------------


def test_task_semantic_bucket_generic_namespaces_metadata_exclusions_and_explicit_prefixes() -> None:
    # Default prefers domain: over other namespaces
    assert _task_semantic_bucket({"task_id": "T-1", "labels": ["service:billing", "domain:payments"]}) == "domain:payments"

    # Generic fallback extracts any non-metadata <namespace>:<value> (layer:, service:, module:, etc.)
    assert _task_semantic_bucket({"task_id": "T-2", "labels": ["env:mac", "priority:p0", "layer:L7"]}) == "layer:l7"
    assert _task_semantic_bucket({"task_id": "T-3", "labels": ["scope:api", "review:out-of-scope", "service:billing"]}) == "service:billing"
    assert _task_semantic_bucket({"task_id": "T-4", "labels": ["track:goal", "status:ready", "acceptance:manual", "module:auth"]}) == "module:auth"

    # Metadata-only or malformed labels fall back to task ID prefix (excluding T/GH)
    meta_only = {
        "task_id": "BILL-9",
        "labels": [
            "env:prod",
            "priority:p1",
            "scope:narrow",
            "review:pending",
            "track:goal",
            "status:wip",
            "acceptance:manual",
            "plain",
            ":empty-ns",
            "empty-val:",
            "domain:   ",
        ],
    }
    assert _task_semantic_bucket(meta_only) == "prefix:BILL"
    assert _task_semantic_bucket({**meta_only, "task_id": "T-9"}) == ""
    assert _task_semantic_bucket({**meta_only, "task_id": "gh-9"}) == ""

    # Explicit semantic_bucket_prefixes follow configured priority order
    pkt = {"task_id": "OPS-1", "labels": ["domain:core", "module:auth", "service:billing"]}
    assert _task_semantic_bucket(pkt, semantic_bucket_prefixes=["service:", "module:"]) == "service:billing"
    assert _task_semantic_bucket(pkt, semantic_bucket_prefixes=["team:", "module:"]) == "module:auth"
    assert _task_semantic_bucket(pkt, semantic_bucket_prefixes=["team:"]) == "prefix:OPS"


def test_plan_review_cohorts_and_runner_coalesce_custom_namespaces_and_inject_mechanical_checks(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    pol = acceptance_batch_policy({"review": {"post_land": {"semantic_bucket_prefixes": ["service:", "module:"]}}})
    assert pol["semantic_bucket_prefixes"] == ["service:", "module:"]

    # Disjoint paths in distinct directories, but sharing semantic bucket -> small tasks coalesce!
    packets = [
        {
            "task_id": "T-1",
            "title": "Invoice writer",
            "owned_paths": ["alpha/invoice.py"],
            "labels": ["service:billing", "env:prod"],
        },
        {
            "task_id": "T-2",
            "title": "Ledger sync",
            "owned_paths": ["beta/ledger.py"],
            "labels": ["service:billing", "priority:p1"],
        },
        {
            "task_id": "T-3",
            "title": "SSO callback",
            "owned_paths": ["gamma/sso.py"],
            "labels": ["module:auth"],
        },
    ]

    cohorts_default = plan_review_cohorts(packets, coalesce_enabled=True, max_tasks=3)
    assert [[p["task_id"] for p in c] for c in cohorts_default] == [["T-1", "T-2"], ["T-3"]]

    # When explicit semantic_bucket_prefixes excludes service:, T-1 & T-2 no longer share a bucket
    cohorts_module_only = plan_review_cohorts(
        packets,
        coalesce_enabled=True,
        max_tasks=3,
        semantic_bucket_prefixes=["module:"],
    )
    assert [[p["task_id"] for p in c] for c in cohorts_module_only] == [["T-1"], ["T-2"], ["T-3"]]

    # Verify run_per_task_reviewers_parallel forwards semantic_bucket_prefixes & mechanical_checks
    seen_prompts: list[str] = []

    def fake_run(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        seen_prompts.append(prompt)
        tids = [tid for tid in ("T-1", "T-2", "T-3") if f"Task `{tid}`" in prompt]
        return {
            "ok": True,
            "profile": profile.to_dict(),
            "prompt_sha256": "abc",
            "elapsed_s": 0.1,
            "payload": {
                "results": [
                    {"task_id": tid, "verdict": "pass", "summary": "ok", "findings": [], "questions": []}
                    for tid in tids
                ],
                "out_of_scope_proposals": [],
            },
        }

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_run)
    prof = ReviewerProfile("claude_opus_high", "agy", "claude-opus-5-5-high", "high", 60, "claude")
    cohort_plan: list[dict[str, Any]] = []
    checks = [{"name": "api-contract", "command": ["pytest", "tests/test_api.py"], "description": "Verify API schema"}]
    run_per_task_reviewers_parallel(
        [prof],
        project_id="demo",
        task_packets=packets,
        workdir=tmp_path,
        coalesce_enabled=True,
        coalesce_max_tasks=3,
        semantic_bucket_prefixes=["service:", "module:"],
        mechanical_checks=checks,
        cohort_plan_out=cohort_plan,
    )
    assert [entry["task_ids"] for entry in cohort_plan] == [["T-1", "T-2"], ["T-3"]]
    assert seen_prompts and all("<mechanical_checks>" in p and "api-contract" in p for p in seen_prompts)

    prompt_without = build_batch_acceptance_prompt("demo", packets[:1])
    assert "<mechanical_checks>" not in prompt_without


# ---------------------------------------------------------------------------
# 4. AcceptanceVerifier.build_mechanical_checks wiring in batch-status
# ---------------------------------------------------------------------------


class _RecordingAcceptanceVerifier:
    def __init__(self, checks: list[dict[str, Any]] | None = None, *, error: Exception | None = None, raw_return: Any = None) -> None:
        self.checks = checks if checks is not None else []
        self.error = error
        self.raw_return = raw_return
        self.calls: list[dict[str, Any]] = []

    def build_mechanical_checks(
        self,
        spec: ProjectSpec,
        *,
        task_ids: tuple[str, ...],
        head_sha: str,
    ) -> list[dict[str, Any]]:
        self.calls.append({"project_id": spec.project_id, "task_ids": task_ids, "head_sha": head_sha})
        if self.error is not None:
            raise self.error
        if self.raw_return is not None:
            return self.raw_return
        return list(self.checks)

    def requires_human_signoff(self, spec: ProjectSpec, task_id: str, goal_item_ids: tuple[str, ...]) -> bool:
        return False


def _registry_with_acceptance(verifier: Any, adapter_name: str = "custom.v1") -> PluginRegistry:
    reg = default_registry()
    base = build_generic_plugin()
    reg.register(
        ProjectPlugin(
            name=adapter_name,
            verify=base.verify,
            review=base.review,
            merge=base.merge,
            wake=base.wake,
            acceptance=verifier,
        )
    )
    return reg


def test_batch_status_wires_acceptance_verifier_build_mechanical_checks(tmp_path: Path) -> None:
    # 1. Generic plugin without AcceptanceVerifier returns empty checks and no error
    app_plain = _make_project_app(tmp_path / "plain")
    st_plain = app_plain.dispatch("GET", "/v1/projects/demo/acceptance/batch-status")
    assert st_plain.status == 200
    assert st_plain.body["mechanical_checks"] == []
    assert st_plain.body["mechanical_checks_error"] is None

    # 2. Custom plugin WITH AcceptanceVerifier receives task_ids & commit_sha fallback when no repo_path configured
    verifier = _RecordingAcceptanceVerifier(
        checks=[
            {"name": "schema-lint", "command": ["python3", "scripts/check_schema.py"], "required": True},
        ]
    )
    app_custom = _make_project_app(
        tmp_path / "custom",
        adapter="custom.v1",
        plugins=_registry_with_acceptance(verifier),
        config={"review": {"post_land": {"batch_size": 1}}},
    )
    app_custom.tasks.add_task("demo", TaskSpec("SVC-1", "Billing endpoint"))
    app_custom.tasks.mark_awaiting_acceptance("demo", "SVC-1", summary={"commit_sha": "a" * 40})

    resp = app_custom.dispatch("GET", "/v1/projects/demo/acceptance/batch-status")
    assert resp.status == 200
    assert resp.body["mechanical_checks"] == [
        {"name": "schema-lint", "command": ["python3", "scripts/check_schema.py"], "required": True}
    ]
    assert resp.body["mechanical_checks_error"] is None
    assert resp.body["trigger"]["should_trigger"] is True
    assert verifier.calls == [{"project_id": "demo", "task_ids": ("SVC-1",), "head_sha": "a" * 40}]

    # 3. Authoritative git repo HEAD takes precedence when verify.repo_path is configured
    repo, head_sha = _init_git_repo(tmp_path / "gitproj")
    verifier_git = _RecordingAcceptanceVerifier(checks=[{"name": "git-probe", "cmd": "git status"}])
    app_git = _make_project_app(
        tmp_path / "gitproj_db",
        adapter="custom.v1",
        plugins=_registry_with_acceptance(verifier_git),
        config={"verify": {"repo_path": str(repo)}, "review": {"post_land": {"batch_size": 1}}},
    )
    app_git.tasks.add_task("demo", TaskSpec("SVC-2", "Repo task"))
    app_git.tasks.mark_awaiting_acceptance("demo", "SVC-2", summary={"commit_sha": "b" * 40})
    st_git = app_git.dispatch("GET", "/v1/projects/demo/acceptance/batch-status").body
    assert st_git["mechanical_checks"] == [{"name": "git-probe", "cmd": "git status"}]
    assert verifier_git.calls == [{"project_id": "demo", "task_ids": ("SVC-2",), "head_sha": head_sha}]

    st_ui = app_git.dispatch("GET", "/ui/api/projects/demo/acceptance/batch-status")
    assert st_ui.status == 200
    assert st_ui.body["mechanical_checks"] == [{"name": "git-probe", "cmd": "git status"}]
    assert st_ui.body["mechanical_checks_error"] is None


def test_batch_status_acceptance_verifier_exception_and_bad_payload_fail_closed(tmp_path: Path) -> None:
    # Exception during build_mechanical_checks must fail-closed: record error, empty checks, block auto-trigger
    failing_verifier = _RecordingAcceptanceVerifier(error=RuntimeError("probe backend unreachable"))
    app_err = _make_project_app(
        tmp_path / "err",
        adapter="custom.v1",
        plugins=_registry_with_acceptance(failing_verifier),
        config={"review": {"post_land": {"batch_size": 1}}},
    )
    app_err.tasks.add_task("demo", TaskSpec("SVC-1", "Needs check"))
    app_err.tasks.mark_awaiting_acceptance("demo", "SVC-1", summary={"commit_sha": "c" * 40})

    resp = app_err.dispatch("GET", "/v1/projects/demo/acceptance/batch-status")
    assert resp.status == 200
    assert resp.body["mechanical_checks"] == []
    assert resp.body["mechanical_checks_error"] == "RuntimeError: probe backend unreachable"
    assert resp.body["trigger"]["should_trigger"] is False
    assert resp.body["trigger"]["mechanical_checks_error"] == "RuntimeError: probe backend unreachable"
    assert "fail-closed" in resp.body["trigger"]["reason"]

    # Malformed non-list[dict] return also fails closed cleanly without 500
    bad_verifier = _RecordingAcceptanceVerifier(raw_return="invalid-not-a-list")
    app_bad = _make_project_app(
        tmp_path / "bad",
        adapter="custom.v1",
        plugins=_registry_with_acceptance(bad_verifier),
        config={"review": {"post_land": {"batch_size": 1}}},
    )
    app_bad.tasks.add_task("demo", TaskSpec("SVC-2", "Bad probe return"))
    app_bad.tasks.mark_awaiting_acceptance("demo", "SVC-2", summary={"commit_sha": "d" * 40})

    resp_bad = app_bad.dispatch("GET", "/v1/projects/demo/acceptance/batch-status")
    assert resp_bad.status == 200
    assert resp_bad.body["mechanical_checks"] == []
    assert resp_bad.body["mechanical_checks_error"] is not None
    assert "TypeError" in resp_bad.body["mechanical_checks_error"]
    assert resp_bad.body["trigger"]["should_trigger"] is False


@pytest.mark.parametrize("remote", [False, True])
def test_review_batch_cli_passes_plugin_results_and_bucket_policy_to_model(tmp_path, monkeypatch, capsys, remote):
    checks = [{"name": "contract-check", "description": "Check contract", "command": ["check", "api"],
               "summary": "FAIL mismatch", "result": {"missing": ["field"]}}]
    prefixes = ["service:", "team:"]
    app = _make_project_app(tmp_path, config={"review": {"post_land": {
        "batch_size": 2, "mechanical_checks": checks, "semantic_bucket_prefixes": prefixes,
    }}})
    tids = ["T-1", "T-2"]
    for tid in tids:
        app.tasks.add_task("demo", TaskSpec(tid, tid, owned_paths=(f"{tid}/code.py",),
                                           labels=("service:shared", f"domain:{tid}")))
        app.tasks.mark_awaiting_acceptance("demo", tid, summary={})

    prompts = []

    def review(profile, *, prompt, workdir):
        prompts.append(prompt)
        return {"ok": True, "profile": profile.to_dict(), "payload": {"results": [
            {"task_id": tid, "verdict": "pass", "summary": "ok", "findings": [], "questions": []}
            for tid in tids
        ]}}

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", review)
    connection = ["--db", str(app.db.path)]
    if remote:
        # Exercise the HTTP client's JSON decoding against the same real routes without a listening socket.
        def urlopen(request, timeout):
            response = _LocalAppClient(app).request(request.get_method(), request.selector)
            return io.BytesIO(json.dumps(response).encode())

        monkeypatch.setattr("urllib.request.urlopen", urlopen)
        connection = ["--core-url", "http://test.invalid"]
    assert cli_main([*connection, "acceptance", "review-batch", "--project", "demo",
                     "--workdir", str(tmp_path), "--reviewers", "claude_opus_high", "--dry-run"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert [c["task_ids"] for c in output["cohorts"]] == [tids]
    prompt, = prompts
    for tag, expected in (("mechanical_checks", checks), ("semantic_bucket_prefixes", prefixes)):
        assert json.loads(prompt.split(f"<{tag}>")[1].split(f"</{tag}>")[0]) == expected
