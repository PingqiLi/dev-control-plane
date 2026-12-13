"""Regression tests for lean Compound: live solution catalog, rework self-compounding, and inject_review."""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
import subprocess

import pytest

from dcp.core import StateDB, TaskSpec
from dcp.core.projects import ProjectSpec
from dcp.executors.acceptance_reviewer import (
    ReviewerProfile,
    build_batch_acceptance_prompt,
    run_pre_land_candidate_review,
)
from dcp.pipeline.compound import (
    build_solution_catalog,
    clear_compound_card_cache,
    compound_review_config,
    load_reviewer_solution_catalog,
)
from dcp.pipeline.review_policy import pre_land_config
from dcp.server import ControlPlaneApp
from dcp.server.services.acceptance_service import _worker_project_config


def _write_card(
    root: Path,
    rel_path: str,
    *,
    card_id: str,
    status: str = "active",
    title: str | None = None,
    mechanism: str = "Guard the contract boundary",
    check: str = "Verify failure boundary",
    applies_to: list[str] | None = None,
    verified_at: str | None = None,
    code_anchors: list[str] | None = None,
    domain: str | None = None,
) -> Path:
    path = root / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "---",
        f"id: {card_id}",
        f"status: {status}",
    ]
    if title is not None:
        lines.append(f'title: "{title}"')
    if domain is not None:
        lines.append(f"domain: {domain}")
    lines.extend([
        f'mechanism: "{mechanism}"',
        f'check: "{check}"',
        "applies_to_paths:",
        *[f"  - {p}" for p in (applies_to or ["src/pkg/parser.py"])],
        f'verified_at: "{verified_at or datetime.now(UTC).date().isoformat()}"',
    ])
    if code_anchors:
        lines.append("code_anchors:")
        lines.extend(f"  - {anchor}" for anchor in code_anchors)
    lines.extend(["---", "", "Detailed solution body.", ""])
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _make_app(tmp_path: Path) -> ControlPlaneApp:
    db = StateDB(tmp_path / "state.db")
    app = ControlPlaneApp(db)
    app.projects.register(ProjectSpec.from_dict({
        "project": {"id": "demo", "summary_language": "zh-CN"},
        "verify": {"repo_path": str(tmp_path), "commands": [{"cmd": ["git", "status"]}]},
        "review": {
            "post_land": {"enabled": True},
            "pre_land": {"mode": "gated"},
        },
    }))
    return app


def _configure(app: ControlPlaneApp, **compound_settings) -> None:
    spec = app.projects.get("demo").spec
    app.projects.update_config(replace(spec, config={**spec.config, "compound": compound_settings}))


def _init_git_repo(repo: Path) -> tuple[str, str, str]:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True,
        ).stdout.strip()

    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "DCP Test")
    src = repo / "src/pkg/parser.py"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text("def parse(raw: str) -> str:\n    return raw.strip()\n", encoding="utf-8")
    _write_card(
        repo,
        "docs/solutions/parser/empty-input.md",
        card_id="parser-empty",
        title="空输入必须 fail-closed",
        applies_to=["src/pkg/parser.py"],
        code_anchors=["src/pkg/parser.py:parse"],
    )
    git("add", ".")
    git("commit", "-m", "base")
    base_sha = git("rev-parse", "HEAD")

    src.write_text("def parse(raw: str) -> str:\n    return raw.strip() if raw else ''\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "candidate")
    head_sha = git("rev-parse", "HEAD")
    tree_oid = git("rev-parse", "HEAD^{tree}")
    return base_sha, head_sha, tree_oid


def test_solution_catalog_filters_inactive_expired_and_broken_anchors(tmp_path: Path) -> None:
    clear_compound_card_cache()
    src = tmp_path / "src/pkg/parser.py"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text("def parse(x):\n    return x\n", encoding="utf-8")

    today = datetime.now(UTC).date().isoformat()
    _write_card(
        tmp_path, "docs/solutions/core/valid-a.md",
        card_id="valid-a", title="解析器必须校验空输入", verified_at=today,
        code_anchors=["src/pkg/parser.py:parse"],
    )
    _write_card(
        tmp_path, "docs/solutions/workflow/valid-b.md",
        card_id="valid-b", mechanism="Fallback uses mechanism when title missing", verified_at=today,
        code_anchors=["src/pkg/parser.py:parse"],
    )
    _write_card(
        tmp_path, "docs/solutions/core/expired.md",
        card_id="expired-card", title="过期卡", verified_at="2020-01-01",
    )
    _write_card(
        tmp_path, "docs/solutions/core/draft.md",
        card_id="draft-card", status="draft", title="草稿卡", verified_at=today,
    )
    _write_card(
        tmp_path, "docs/solutions/core/broken.md",
        card_id="broken-card", title="断锚卡", verified_at=today,
        code_anchors=["src/pkg/parser.py:nonexistent_symbol"],
    )

    spec = ProjectSpec.from_dict({
        "project": {"id": "demo"},
        "verify": {"repo_path": str(tmp_path), "commands": [{"cmd": ["git", "status"]}]},
        "compound": {"enabled": True, "inject_author": True},
    })
    catalog = build_solution_catalog(spec)
    assert catalog == [
        "[core] 解析器必须校验空输入 -> docs/solutions/core/valid-a.md",
        "[workflow] Fallback uses mechanism when title missing -> docs/solutions/workflow/valid-b.md",
    ]
    assert len(build_solution_catalog(spec, max_cards=1)) == 1
    assert build_solution_catalog(spec, max_bytes=10) == []


def test_author_context_receives_catalog_for_empty_or_unmatched_paths_and_respects_holdout(tmp_path: Path) -> None:
    clear_compound_card_cache()
    app = _make_app(tmp_path)
    try:
        src = tmp_path / "src/pkg/parser.py"
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_text("def parse(x):\n    return x\n", encoding="utf-8")
        _write_card(
            tmp_path, "docs/solutions/parser/empty.md",
            card_id="parser-empty", title="空输入不得静默放行",
            applies_to=["src/pkg/parser.py"], code_anchors=["src/pkg/parser.py:parse"],
        )
        app.tasks.add_task("demo", TaskSpec("T-1", "Holdout matched task", owned_paths=("src/pkg/parser.py",)))
        app.tasks.add_task("demo", TaskSpec("T-EMPTY", "Audit with no paths", owned_paths=()))
        app.tasks.add_task("demo", TaskSpec("T-OTHER", "Touch unrelated path", owned_paths=("src/other.py",)))

        # Disabled compound: no mount or catalog.
        ctx_disabled = app.dispatch("GET", "/v1/projects/demo/tasks/T-EMPTY/context", query={"view": "author"}).body["context"]
        assert "compound_mount" not in ctx_disabled

        # Enabled inject_author: empty paths and unmatched paths still receive the live catalog.
        _configure(app, enabled=True, inject_author=True, holdout_pct=0)
        for tid in ("T-EMPTY", "T-OTHER"):
            ctx = app.dispatch("GET", f"/v1/projects/demo/tasks/{tid}/context", query={"view": "author"}).body["context"]
            assert "compound_lessons" not in ctx
            assert ctx["compound_mount"]["count"] == 0
            assert ctx["compound_mount"]["catalog"] == [
                "[parser] 空输入不得静默放行 -> docs/solutions/parser/empty.md",
            ]

        # Holdout task must not leak catalog or lessons (T-1 hashes into bucket 9 < 50).
        _configure(app, enabled=True, inject_author=True, holdout_pct=50)
        ctx_holdout = app.dispatch("GET", "/v1/projects/demo/tasks/T-1/context", query={"view": "author"}).body["context"]
        assert "compound_lessons" not in ctx_holdout
        assert "catalog" not in ctx_holdout["compound_mount"]
    finally:
        app.db.close()


def test_rework_guidance_and_guide_rules_reflect_in_task_compounding(tmp_path: Path) -> None:
    clear_compound_card_cache()
    app = _make_app(tmp_path)
    try:
        app.tasks.add_task("demo", TaskSpec("T-CLEAN", "Clean task", owned_paths=("src/pkg/parser.py",)))
        app.tasks.add_task(
            "demo",
            TaskSpec(
                "T-REWORK",
                "Rejected task",
                owned_paths=("src/pkg/parser.py",),
                context={
                    "review_reject_count": 1,
                    "review_feedback": {
                        "verdict": "reject",
                        "summaries": ["Missing empty input check"],
                        "findings": [{"finding_id": "F-1", "severity": "major", "location": "src/pkg/parser.py:1",
                                      "detail": "Empty string silently returns"}],
                    },
                },
            ),
        )

        # Disabled compound: rework_guidance exists on full view, but has no compound_rework_prompt.
        full_off = app.dispatch("GET", "/v1/projects/demo/tasks/T-REWORK/context", query={"full": "true"}).body["context"]
        assert "rework_guidance" in full_off
        assert "compound_rework_prompt" not in full_off["rework_guidance"]

        # Enabled inject_author + inject_review: rework task gets compound_rework_prompt, clean task does not invent rework_guidance.
        _configure(app, enabled=True, inject_author=True, inject_review=True)
        full_on = app.dispatch("GET", "/v1/projects/demo/tasks/T-REWORK/context", query={"full": "true"}).body["context"]
        prompt = full_on["rework_guidance"]["compound_rework_prompt"]
        assert "docs/solutions/" in prompt and "zh-CN" in prompt and "code_anchors" in prompt

        clean_on = app.dispatch("GET", "/v1/projects/demo/tasks/T-CLEAN/context", query={"full": "true"}).body["context"]
        assert "rework_guidance" not in clean_on

        guide_text = app.dispatch("GET", "/v1/projects/demo/guide").body["markdown"]
        assert "compound_mount.catalog" in guide_text
        assert "<solution_catalog>" in guide_text
    finally:
        app.db.close()


def test_reviewer_catalog_forwarding_prompt_rendering_and_pre_land_wiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_compound_card_cache()
    repo = tmp_path / "repo"
    base_sha, head_sha, tree_oid = _init_git_repo(repo)

    # Disabled inject_review returns empty catalog and None review config.
    cfg_off = {"compound": {"enabled": True, "inject_author": True, "inject_review": False}}
    assert compound_review_config(cfg_off) is None
    assert load_reviewer_solution_catalog(cfg_off, repo) == []

    # Enabled inject_review loads verified active catalog entries.
    cfg_on = {"compound": {"enabled": True, "inject_author": True, "inject_review": True}}
    assert compound_review_config(cfg_on) == {
        "enabled": True, "inject_review": True, "solutions_dir": "docs/solutions", "card_review_days": 30,
    }
    catalog = load_reviewer_solution_catalog(cfg_on, repo)
    assert catalog == ["[parser] 空输入必须 fail-closed -> docs/solutions/parser/empty-input.md"]

    # Prompt rendering includes <solution_catalog> for normal review and omits it for scoped_checklist or empty.
    normal_prompt = build_batch_acceptance_prompt(
        "demo",
        [{"task_id": "T-1", "title": "Fix parser", "owned_paths": ["src/pkg/parser.py"]}],
        solution_catalog_lines=catalog,
    )
    assert "<solution_catalog>" in normal_prompt
    assert "docs/solutions/parser/empty-input.md" in normal_prompt
    assert "quote-first grounding" in normal_prompt

    empty_prompt = build_batch_acceptance_prompt(
        "demo",
        [{"task_id": "T-1", "title": "Fix parser", "owned_paths": ["src/pkg/parser.py"]}],
        solution_catalog_lines=[],
    )
    assert "<solution_catalog>" not in empty_prompt

    scoped_prompt = build_batch_acceptance_prompt(
        "demo",
        [{
            "task_id": "T-1", "title": "Archive",
            "review_profile_spec": {"mode": "scoped_checklist", "summary": "Archive redline", "focus_checks": ["Check archive"]},
        }],
        solution_catalog_lines=catalog,
    )
    assert "<solution_catalog>" not in scoped_prompt

    # _worker_project_config and /acceptance/batch-status forward minimal compound config when inject_review=True.
    app = _make_app(tmp_path)
    try:
        spec_off = app.projects.get("demo").spec
        assert "compound" not in _worker_project_config(spec_off, pre_land_config(spec_off))
        st_off = app.dispatch("GET", "/v1/projects/demo/acceptance/batch-status").body
        assert "compound" not in st_off

        _configure(app, enabled=True, inject_review=True)
        spec_on = app.projects.get("demo").spec
        assert _worker_project_config(spec_on, pre_land_config(spec_on))["compound"] == {
            "enabled": True, "inject_review": True, "solutions_dir": "docs/solutions", "card_review_days": 30,
        }
        st_on = app.dispatch("GET", "/v1/projects/demo/acceptance/batch-status").body
        assert st_on["compound"] == {
            "enabled": True, "inject_review": True, "solutions_dir": "docs/solutions", "card_review_days": 30,
        }
    finally:
        app.db.close()

    # End-to-end check: run_pre_land_candidate_review delivers <solution_catalog> into the reviewer prompt.
    captured_prompts: list[str] = []

    def fake_run_reviewer(profile, *, prompt, workdir):
        captured_prompts.append(prompt)
        return {
            "ok": True,
            "profile": profile.to_dict(),
            "elapsed_s": 0.01,
            "prompt_sha256": "a" * 16,
            "payload": {
                "results": [{
                    "task_id": "T-1", "verdict": "pass", "summary": "Verified clean.",
                    "findings": [], "questions": [], "locked_finding_statuses": [],
                }],
                "out_of_scope_proposals": [],
            },
        }

    from dcp.executors import acceptance_reviewer as ar
    monkeypatch.setattr(ar, "run_reviewer_profile", fake_run_reviewer)
    review_cfg = {
        "review": {
            "post_land": {
                "auto_route_by_author": False,
                "default_reviewers": ["claude_opus_high"],
            },
            "pre_land": {"mode": "gated"},
        },
        "compound": {"enabled": True, "inject_review": True},
    }
    res = run_pre_land_candidate_review(
        task_packet={"project_id": "demo", "task_id": "T-1", "title": "Fix parser", "owned_paths": ["src/pkg/parser.py"]},
        base_sha=base_sha,
        head_sha=head_sha,
        candidate_tree_oid=tree_oid,
        workdir=repo,
        project_config=review_cfg,
        solution_catalog_lines=load_reviewer_solution_catalog(review_cfg, repo),
    )
    assert res["verdict"] == "pass"
    assert len(captured_prompts) == 1
    assert "<solution_catalog>" in captured_prompts[0]
    assert "docs/solutions/parser/empty-input.md" in captured_prompts[0]
