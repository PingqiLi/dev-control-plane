"""End-to-end tests for PIPE-216: Compound human-readable layer, language preference, backfill, and strict card checks."""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
from pathlib import Path
from unittest.mock import Mock

import pytest

from dcp.cli import compound as compound_cli
from dcp.cli.main import build_parser
from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.core.auth import Authenticator
from dcp.core.errors import NotFoundError, ValidationError
from dcp.core.projects import (
    DEFAULT_SUMMARY_LANGUAGE,
    resolve_compound_config,
    resolve_compound_summary_language,
    resolve_project_summary_language,
    validate_compound_config,
    validate_language_tag,
)
from dcp.pipeline import compound as c
from dcp.server import ControlPlaneApp
from dcp.server.ui import UI_JS
from dcp.server.ui.compound import render_compound_inner_html

NOW = 1_797_004_000.0


def _card_md(
    card_id: str,
    *,
    title: str | None = None,
    plain_summary: str | None = None,
    extra_path: str = "src/core/app.py",
) -> str:
    lines = [
        "---",
        f"id: {card_id}",
        "status: active",
    ]
    if title is not None:
        lines.append(f'title: {json.dumps(title, ensure_ascii=False)}')
    if plain_summary is not None:
        lines.append(f'plain_summary: {json.dumps(plain_summary, ensure_ascii=False)}')
    lines.extend(
        [
            "mechanism: Silent fallback hides invalid input boundaries.",
            "check: Assert invalid input raises ValidationError before side effects.",
            f"applies_to_paths: [{extra_path}]",
            "verified_at: 2026-12-10",
            "---",
            "Keep boundary validation fail-closed.",
            "",
        ]
    )
    return "\n".join(lines)


def test_bcp47_language_validation_inheritance_and_defaults() -> None:
    assert DEFAULT_SUMMARY_LANGUAGE == "en"
    assert resolve_project_summary_language(None) == "en"
    assert resolve_compound_summary_language({}) == "en"
    assert resolve_compound_config(None)["summary_language"] is None

    # Canonicalization of valid BCP-47 tags
    assert validate_language_tag("zh-cn") == "zh-CN"
    assert validate_language_tag("en-us") == "en-US"
    assert validate_language_tag("zh-hans-cn") == "zh-Hans-CN"
    assert validate_language_tag("ja") == "ja"

    # Reject invalid / injection-like tags
    for bad in ("", "   ", "zh CN", "en; rm -rf /", "123", "a", "toolong-" + "x" * 30, 42):
        with pytest.raises(ValidationError):
            validate_language_tag(bad)

    # Inheritance: compound.summary_language overrides summary_language, which overrides legacy language
    assert resolve_project_summary_language({"language": "ja"}) == "ja"
    assert resolve_project_summary_language({"language": "ja", "summary_language": "zh-cn"}) == "zh-CN"
    assert resolve_compound_summary_language({"summary_language": "zh-cn"}) == "zh-CN"
    assert resolve_compound_summary_language({"summary_language": "zh-cn", "compound": {"summary_language": "fr"}}) == "fr"
    assert resolve_compound_summary_language({"summary_language": "zh-cn", "compound": {"summary_language": None}}) == "zh-CN"

    # ProjectSpec round-trip canonicalizes both top-level and compound summary_language
    spec = ProjectSpec.from_dict({"id": "demo", "summary_language": "zh-cn", "compound": {"summary_language": "ja"}})
    assert spec.config["summary_language"] == "zh-CN"
    assert spec.config["compound"]["summary_language"] == "ja"
    assert validate_compound_config({"summary_language": None}) == {"summary_language": None}


def test_card_frontmatter_human_layer_backward_compat_and_strict_mode(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src/core").mkdir(parents=True)
    (repo / "src/core/app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    sol_dir = repo / "docs/solutions/core"
    sol_dir.mkdir(parents=True)

    legacy_md = _card_md("legacy-card")
    human_md = _card_md(
        "human-card",
        title="防止空配置跳过校验",
        plain_summary="配置缺失时应立即报错停止，避免带着不完整状态继续执行并产生错误结果。",
    )
    (sol_dir / "legacy-card.md").write_text(legacy_md, encoding="utf-8")
    (sol_dir / "human-card.md").write_text(human_md, encoding="utf-8")

    # Backward-compatible parse accepts legacy card and reports missing_human_fields
    card_legacy, errs = c.parse_compound_card_markdown(legacy_md, rel_path="docs/solutions/core/legacy-card.md")
    assert not errs and card_legacy is not None
    assert card_legacy.title is None and card_legacy.plain_summary is None
    assert card_legacy.missing_human_fields() == ["title", "plain_summary"]

    # Strict parse rejects missing or empty title / plain_summary
    strict_card, strict_errs = c.parse_compound_card_markdown(
        legacy_md, rel_path="docs/solutions/core/legacy-card.md", require_human_summary=True,
    )
    assert strict_card is None and any("title" in e for e in strict_errs)

    card_human, errs_h = c.parse_compound_card_markdown(
        human_md, rel_path="docs/solutions/core/human-card.md", require_human_summary=True,
    )
    assert not errs_h and card_human is not None
    assert card_human.title == "防止空配置跳过校验"
    assert card_human.missing_human_fields() == []

    # Length bounds enforced even in non-strict mode when fields are present
    too_long = _card_md("long-card", title="t" * 161, plain_summary="ok")
    assert c.parse_compound_card_markdown(too_long, rel_path="docs/solutions/core/long.md")[0] is None
    too_long_ps = _card_md("long-ps", title="ok", plain_summary="p" * 401)
    assert c.parse_compound_card_markdown(too_long_ps, rel_path="docs/solutions/core/long.md")[0] is None

    spec = ProjectSpec.from_dict({
        "id": "demo",
        "verify": {"repo_path": str(repo), "commands": [{"name": "ok", "cmd": ["true"]}]},
        "compound": {"enabled": True},
    })
    compat = c.load_compound_cards(spec, repo_dir=repo)
    assert len(compat["cards"]) == 2 and not compat["invalid_cards"]
    assert compat["missing_human_summary_cards"] == [{
        "card_id": "legacy-card",
        "rel_path": "docs/solutions/core/legacy-card.md",
        "missing_fields": ["title", "plain_summary"],
    }]

    strict_loaded = c.load_compound_cards(spec, repo_dir=repo, require_human_summary=True)
    assert [card.card_id for card in strict_loaded["cards"]] == ["human-card"]
    assert len(strict_loaded["invalid_cards"]) == 1
    assert strict_loaded["invalid_cards"][0]["path"] == "docs/solutions/core/legacy-card.md"

    # Match mounts prefer human title when available
    matched = c.match_compound_cards_for_task([card_human], ["src/core/app.py"], now=NOW)
    assert matched["mounts"][0]["title"] == "防止空配置跳过校验"


def test_settings_guide_and_governance_ac_propagate_summary_language(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src/core").mkdir(parents=True)
    (repo / "src/core/app.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "docs/solutions").mkdir(parents=True)
    (repo / "docs/solutions/card.md").write_text(
        _card_md("c1", title="Check guard", plain_summary="Prevent silent errors."), encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@e.invalid", "add", "."], check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@e.invalid", "commit", "-q", "-m", "init"],
        check=True,
    )

    auth = Authenticator.from_dict(
        {"principals": [
            {"name": "reader", "token_env": "R_TOK", "projects": ["demo"], "scopes": ["tasks:read", "projects:read"]},
            {"name": "writer", "token_env": "W_TOK", "projects": ["demo"],
             "scopes": ["tasks:read", "tasks:write", "projects:read", "projects:write"]},
        ]},
        environ={"R_TOK": "test-reader-token-0001", "W_TOK": "test-writer-token-0002"},
    )
    app = ControlPlaneApp(StateDB(tmp_path / "db.sqlite3"), auth=auth)
    app.projects.register(
        ProjectSpec.from_dict({
            "id": "demo",
            "verify": {"repo_path": str(repo), "commands": [{"name": "ok", "cmd": ["true"]}]},
            "compound": {"enabled": True, "collect": True, "distill": True, "inject_author": True},
        })
    )

    def req(method: str, path: str, actor: str = "writer", body: dict | None = None, query: dict | None = None):
        tok = "test-writer-token-0002" if actor == "writer" else "test-reader-token-0001"
        return app.dispatch(
            method, path,
            headers={"Authorization": f"Bearer {tok}",
                     "Content-Type": "application/json"},
            raw_body=json.dumps(body or {}).encode(),
            query=query,
        )

    # Default language is 'en' in settings and guide
    s0 = req("GET", "/v1/projects/demo/settings", "reader").body
    assert s0["sections"]["overview"]["summary_language"]["value"] == "en"
    assert s0["sections"]["patrol"]["compound"]["value"]["summary_language"] == "en"

    # Settings draft preview & apply supports summary_language and compound.summary_language
    prev = req("POST", "/v1/projects/demo/settings/patch-preview", "reader",
               {"changes": {"summary_language": "zh-cn", "compound.summary_language": "ja"}})
    assert prev.status == 200, prev.body
    parsed_toml = tomllib.loads(prev.body["toml"])
    assert parsed_toml["summary_language"] == "zh-CN"
    assert parsed_toml["compound"]["summary_language"] == "ja"

    patched = req("PATCH", "/v1/projects/demo", "writer", {
        "changes": {"summary_language": "zh-cn"},
        "expected_updated_at": prev.body["expected_updated_at"],
    })
    assert patched.status == 200, patched.body

    # Settings HTML page renders editable language fields with strict CSP
    settings_page = req("GET", "/ui/projects/demo", "reader", query={"view": "settings", "section": "patrol"})
    html = settings_page.raw_bytes.decode("utf-8")
    assert 'name="summary_language"' in html and 'value="zh-CN"' in html
    assert 'name="compound.summary_language"' in html
    assert 'style="' not in html and "onclick=" not in html

    # Guide JSON + markdown surface summary_language and compound human-layer rule
    guide = req("GET", "/v1/projects/demo/guide", "reader").body
    assert guide["summary_language"] == "zh-CN"
    assert guide["compound_summary_language"] == "zh-CN"
    assert "`zh-CN`" in guide["markdown"]
    assert "plain_summary" in guide["markdown"]

    # Dynamic card acceptance criteria carries configured BCP-47 language
    spec = app.projects.get("demo").spec
    ac = c.card_acceptance_criteria(spec.config)
    assert "'zh-CN'" in ac and "plain_summary" in ac and "title" in ac
    assert "'en'" in c.card_acceptance_criteria({})

    # Cards endpoint supports strict=true
    cards_ok = req("GET", "/v1/projects/demo/compound/cards", "reader", query={"strict": "true"})
    assert cards_ok.status == 200 and cards_ok.body["strict"] is True
    assert cards_ok.body["summary_language"] == "zh-CN"
    assert len(cards_ok.body["cards"]) == 1 and not cards_ok.body["invalid_cards"]


def test_backfill_proposals_pipeline_http_and_cli(tmp_path: Path) -> None:
    auth = Authenticator.from_dict(
        {"principals": [
            {"name": "reader", "token_env": "R_TOK", "projects": ["demo"], "scopes": ["tasks:read"]},
            {"name": "writer", "token_env": "W_TOK", "projects": ["demo"], "scopes": ["tasks:read", "tasks:write"]},
        ]},
        environ={"R_TOK": "test-reader-token-0001", "W_TOK": "test-writer-token-0002"},
    )
    app = ControlPlaneApp(StateDB(tmp_path / "db.sqlite3"), auth=auth)
    spec = ProjectSpec.from_dict({"id": "demo", "compound": {"enabled": True, "collect": True, "distill": True}})
    app.projects.register(spec)

    # Seed legacy persisted proposals: one missing plain_summary, one with plain_summary, one adopted
    legacy_props = [
        {"proposal_id": "prop-legacy1", "kind": "guard_test", "title": "Legacy 1",
         "target_paths": ["src/a.py"], "mechanism": "m1", "check": "c1", "evidence_tasks": ["T-1"],
         "rationale": "r1", "status": "pending", "adopted_task_id": None, "dismissed_reason": None,
         "recorded_at": NOW - 200},
        {"proposal_id": "prop-hasps", "kind": "guard_test", "title": "Has PS", "plain_summary": "Existing summary.",
         "target_paths": ["src/b.py"], "mechanism": "m2", "check": "c2", "evidence_tasks": ["T-2"],
         "rationale": "r2", "status": "pending", "adopted_task_id": None, "dismissed_reason": None,
         "recorded_at": NOW - 100},
        {"proposal_id": "prop-done", "kind": "guard_test", "title": "Already adopted",
         "target_paths": ["src/c.py"], "mechanism": "m3", "check": "c3", "evidence_tasks": ["T-3"],
         "rationale": "r3", "status": "adopted", "adopted_task_id": "T-9", "dismissed_reason": None,
         "recorded_at": NOW - 300},
    ]
    app.db.kv_cas_put("demo", c.COMPOUND_KV_NAMESPACE, c.COMPOUND_KV_KEY,
                      {"pending_proposals": legacy_props}, expected_version=0, now=NOW)

    def post(actor: str, body: dict):
        tok = "test-writer-token-0002" if actor == "writer" else "test-reader-token-0001"
        return app.dispatch(
            "POST", "/v1/projects/demo/compound/proposals/backfill",
            headers={"Authorization": f"Bearer {tok}",
                     "Content-Type": "application/json"},
            raw_body=json.dumps(body).encode(),
        )

    # Reader forbidden
    assert post("reader", {"updates": [{"proposal_id": "prop-legacy1", "plain_summary": "x"}]}).status == 403

    # Reject empty / whitespace plain_summary & unknown ID
    assert post("writer", {"updates": [{"proposal_id": "prop-legacy1", "plain_summary": "   "}]}).status == 400
    assert post("writer", {"updates": [{"proposal_id": "prop-missing", "plain_summary": "ok"}]}).status == 404

    # Batch backfill updates missing pending, skips already_has_plain_summary & status_adopted
    resp = post("writer", {
        "updates": [
            {"proposal_id": "prop-legacy1", "plain_summary": "缺少必要目录时直接中止清理，防止误删仍在使用的镜像。"},
            {"proposal_id": "prop-hasps", "plain_summary": "Should be skipped without overwrite."},
            {"proposal_id": "prop-done", "plain_summary": "Should be skipped because adopted."},
        ],
    })
    assert resp.status == 200, resp.body
    assert resp.body["updated_count"] == 1
    assert resp.body["updated"][0]["proposal_id"] == "prop-legacy1"
    assert {s["proposal_id"]: s["reason"] for s in resp.body["skipped"]} == {
        "prop-hasps": "already_has_plain_summary",
        "prop-done": "status_adopted",
    }
    audit = app.db.list_audit("demo", entity_type="compound", action="proposal_summaries_backfilled")
    assert len(audit) == 1 and audit[0]["actor"] == "writer"

    # Overwrite mode updates existing summary
    resp2 = post("writer", {
        "overwrite": True,
        "updates": [{"proposal_id": "prop-hasps", "plain_summary": "Updated summary.", "title": "Updated title"}],
    })
    assert resp2.status == 200 and resp2.body["updated_count"] == 1
    saved = {p["proposal_id"]: p for p in c.load_compound_state(app.db, "demo")[1]["pending_proposals"]}
    assert saved["prop-legacy1"]["plain_summary"] == "缺少必要目录时直接中止清理，防止误删仍在使用的镜像。"
    assert saved["prop-hasps"]["plain_summary"] == "Updated summary."
    assert saved["prop-hasps"]["title"] == "Updated title"

    # CLI backfill-proposals --file parses JSON and posts cleanly
    batch_file = tmp_path / "backfill.json"
    batch_file.write_text(json.dumps([{"proposal_id": "prop-legacy1", "plain_summary": "Via CLI"}]), encoding="utf-8")
    parser = build_parser()
    args = parser.parse_args(["compound", "backfill-proposals", "--project", "demo", "--file", str(batch_file), "--overwrite"])
    client = Mock()
    client.request.return_value = {"updated_count": 1}
    emitted = []
    assert compound_cli.run_compound_command(project_id="demo", args=args, client=client, emit=emitted.append) == 0
    client.request.assert_called_once_with(
        "POST", "/v1/projects/demo/compound/proposals/backfill",
        {"updates": [{"proposal_id": "prop-legacy1", "plain_summary": "Via CLI"}], "overwrite": True},
    )


def test_distill_prompt_uses_configured_language_and_ui_sorts_proposals_with_age() -> None:
    parser = build_parser()
    args = parser.parse_args(["compound", "distill", "--project", "demo", "--dry-run", "--force"])
    dossier = {"mode": "fast", "dossier_sha256": "abc123", "summary_language": "zh-CN", "cases": [{"summary": "x"}],
               "active_cards": []}
    captured = {}

    class FakeHarness:
        def run(self, **kwargs):
            captured["prompt"] = kwargs["prompt"]
            return {"ok": True, "payload": {"mode": "fast", "summary": "汇总", "proposals": [],
                                            "retire_candidates": [], "merge_candidates": [], "renew_candidates": [],
                                            "no_action_reason": "无", "dossier_sha256": "abc123"}}

    class FakeRegistry:
        local_reviewers: dict = {}
        def has(self, name): return name == "codex"
        def resolve(self, name): return Mock(name="codex", family="openai", headless_run=FakeHarness())

    client = Mock()
    client.token = None
    client.token_env = None
    client.request.side_effect = [
        {"effective": {"distill": True, "collect": False}, "triggers": {"due": True}},
        dossier,
        {"config": {"summary_language": "zh-CN",
                    "compound": {"reviewer_profile": "r1"},
                    "review": {"post_land": {"reviewers": {"r1": {"cli": "codex", "model": "demo"}}}}}},
    ]
    out = []
    assert compound_cli.run_compound_command(project_id="demo", args=args, client=client,
                                             emit=out.append, registry=FakeRegistry()) == 0
    assert "BCP-47): 'zh-CN'" in captured["prompt"]
    assert "REQUIRED non-empty string" in captured["prompt"]

    # UI proposal queue puts proposals with plain_summary ahead of legacy empty ones, newest first, and renders age
    overview = {
        "summary": {"total_projects": 1, "enabled_projects": 1, "projects_due": []},
        "projects": [{
            "project_id": "demo", "enabled": True,
            "effective": {"collect": True, "distill": True, "inject_author": True, "inject_review": False},
            "config": {"auto_create_governance_tasks": False, "solutions_dir": "docs/solutions"},
            "card_health": {"active": 1, "expired": 0, "invalid": 0, "broken_anchor_count": 0},
            "card_drift": {"broken_anchor_cards": []},
            "triggers": {"due": False, "fast": {"due": False}, "slow": {"due": False}},
            "velocity": {"done_14d": 1, "done_per_active_day_14d": 1},
            "pending_proposals": [
                {"project_id": "demo", "proposal_id": "p-old-empty", "kind": "guard_test", "status": "pending",
                 "title": "Legacy Empty", "mechanism": "Old tech detail", "recorded_at": NOW - 7200},
                {"project_id": "demo", "proposal_id": "p-older-ps", "kind": "guard_test", "status": "pending",
                 "title": "Older With Summary", "plain_summary": "Older readable summary.", "recorded_at": NOW - 3600},
                {"project_id": "demo", "proposal_id": "p-newest-ps", "kind": "guard_test", "status": "pending",
                 "title": "Newest With Summary", "plain_summary": "Newest readable summary.", "recorded_at": NOW - 120},
            ],
            "recent_runs": [],
            "cards": [{
                "project_id": "demo", "card_id": "internal-slug-id", "title": "人类可读中文标题",
                "plain_summary": "人读白话避坑说明。", "status": "active",
                "mechanism": "Internal technical mechanism", "check": "Technical check",
                "applies_to_paths": ["src/core/app.py"], "verified_at": "2026-12-10",
                "rel_path": "docs/solutions/core/internal-slug-id.md",
            }],
            "roi_summary": {},
        }],
        "global_proposals": [], "global_runs": [], "global_cards": [],
    }
    html = render_compound_inner_html(overview, active_pid="demo", ts_now=NOW)
    assert html.index("Newest With Summary") < html.index("Older With Summary") < html.index("Legacy Empty")
    assert "2 分钟前" in html and "1 小时前" in html
    # Card face shows human title & plain_summary, hides English slug card_id inside modal payload
    proj_sec = html.split('data-compound-scope-panel="project"', 1)[1].split('data-compound-scope-panel="global"', 1)[0]
    card_art = re.search(r'<article class="compound-solution-card\b.*?</article>', proj_sec, re.S).group(0)
    card_face = card_art.split('<textarea class="hidden js-solution-card-data"', 1)[0].split(">", 1)[1]
    assert "人类可读中文标题" in card_face and "人读白话避坑说明。" in card_face
    assert "internal-slug-id" not in card_face
    assert "src/core/app.py" not in card_face
    assert 'style="' not in html and "onclick=" not in html
    assert subprocess.run(["node", "--check"], input=UI_JS, text=True, capture_output=True).returncode == 0
