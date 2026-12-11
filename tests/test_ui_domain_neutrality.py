"""Tests for UI-44: domain neutrality across UI, goal_catalog, CLI, tasks router, and CSS."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

from dcp.core.db import StateDB
from dcp.core.projects import ProjectSpec
from dcp.core.tasks import TaskSpec
from dcp.pipeline.goal_catalog import (
    DEFAULT_GATE_SCOPE_LABELS,
    NON_GATE_LABEL_MARKERS,
    TASK_TRACK_LABELS,
    TASK_TRACK_SPECS,
    classify_unbound_task_track,
    has_gate_scope_label,
    has_non_gate_label,
    load_project_goal_catalog,
    parse_goal_catalog,
    resolve_goal_catalog_track_policy,
    resolve_task_track_label,
)
from dcp.server.app import ControlPlaneApp
from dcp.server.ui import UI_CSP, UI_CSS, UI_SECURITY_HEADERS, _post_gate_stage_badge

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "dcp"
FORBIDDEN_DOMAIN_TERMS_RE = re.compile(
    r"pre-live|pre_live|post-promotion|post-go-live|post_go_live|go-live|实盘|投产后|roadmap:parked",
    re.IGNORECASE,
)


def _init_catalog_repo(tmp_path: Path, catalog: dict[str, Any]) -> Path:
    bare = tmp_path / "repo.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "checkout", "-B", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "config", "user.name", "Test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    cat_path = work / "docs" / "catalog.json"
    cat_path.parent.mkdir(parents=True, exist_ok=True)
    cat_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "seed catalog"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "origin", "main"], check=True, capture_output=True)
    return bare


def test_src_dcp_has_zero_quant_domain_hardcoding() -> None:
    """All Python, CSS, and JS files under src/dcp/ must remain 100% free of live-trading domain terms."""
    hits: list[str] = []
    for ext in ("*.py", "*.css", "*.js"):
        for path in sorted(SRC_ROOT.rglob(ext)):
            text = path.read_text(encoding="utf-8")
            for idx, line in enumerate(text.splitlines(), start=1):
                if FORBIDDEN_DOMAIN_TERMS_RE.search(line):
                    rel = path.relative_to(SRC_ROOT)
                    hits.append(f"{rel}:{idx}: {line.strip()}")
    assert hits == [], "Domain-specific terms leaked into src/dcp:\n" + "\n".join(hits)


def test_default_track_and_label_sets_are_domain_neutral() -> None:
    assert TASK_TRACK_LABELS["gate"] == "scope:gate"
    assert DEFAULT_GATE_SCOPE_LABELS == frozenset({"scope:gate", "scope:release"})
    assert NON_GATE_LABEL_MARKERS == ("post-gate",)
    for spec in TASK_TRACK_SPECS:
        for val in spec.values():
            assert not FORBIDDEN_DOMAIN_TERMS_RE.search(val), f"Domain leak in TASK_TRACK_SPECS: {spec}"

    # Default policy maps --track gate -> scope:gate
    assert resolve_task_track_label("gate") == "scope:gate"
    assert resolve_goal_catalog_track_policy({"goal_catalog": {"repo_relpath": "docs/cat.json"}})["gate_track_label"] == "scope:gate"

    # Without explicit project configuration, quant-specific labels are NOT recognized as built-ins
    assert has_gate_scope_label(["scope:pre-live"]) is False
    assert has_gate_scope_label(["scope:gate"]) is True
    assert has_gate_scope_label(["scope:release"]) is True
    assert has_non_gate_label(["scope:post-promotion"]) is False
    assert has_non_gate_label(["post-go-live"]) is False
    assert has_non_gate_label(["stage:post_go_live"]) is False
    assert has_non_gate_label(["roadmap:parked"]) is False
    assert has_non_gate_label(["post-gate"]) is True
    assert has_non_gate_label(["scope:post-gate"]) is True
    assert classify_unbound_task_track(["bug", "scope:pre-live"]) == "bug"

    # With declarative project configuration, custom labels work seamlessly
    assert has_gate_scope_label(["scope:pre-live"], gate_scope_labels=["scope:pre-live"]) is True
    assert classify_unbound_task_track(["bug", "scope:pre-live"], gate_scope_labels=["scope:pre-live"]) == "gate_unbound"
    assert has_non_gate_label(
        ["scope:post-promotion"],
        extra_non_gate_labels=["scope:post-promotion", "roadmap:parked"],
    ) is True
    assert resolve_task_track_label("gate", {"goal_catalog": {"gate_scope_labels": ["scope:pre-live"]}}) == "scope:pre-live"


def test_stage_badge_defaults_declarative_config_and_xss_safety() -> None:
    # Built-in default only knows `post_gate`
    assert _post_gate_stage_badge(None) == ("post_gate", "后续改进", "stage-post-gate", "单独跟踪的后续事项")
    assert _post_gate_stage_badge("post_gate") == ("post_gate", "后续改进", "stage-post-gate", "单独跟踪的后续事项")

    # Unconfigured stage keys fall back neutrally with CSS-safe slug class and zero quant labels
    key, lbl, cls, tip = _post_gate_stage_badge("canary_soak")
    assert (key, lbl, cls, tip) == ("canary_soak", "canary_soak", "stage-custom stage-canary-soak", "阶段：canary_soak")
    _, pre_lbl, pre_cls, pre_tip = _post_gate_stage_badge("pre_live_soak")
    assert pre_lbl == "pre_live_soak"
    assert "实盘" not in pre_lbl and "实盘" not in pre_tip
    assert pre_cls == "stage-custom stage-pre-live-soak"
    _, post_lbl, post_cls, post_tip = _post_gate_stage_badge("post_go_live")
    assert post_lbl == "post_go_live"
    assert "投产后" not in post_lbl and "投产后" not in post_tip
    assert post_cls == "stage-custom stage-post-go-live"

    # Declarative stage_labels support string shorthand and structured {label, tooltip, tone}
    cfg = {
        "canary_soak": {"label": "灰度观察", "tooltip": "灰度观察窗", "tone": "ready"},
        "v2_evolution": {"label": "下期演进", "tone": "goal"},
        "quick_note": "快速跟进",
    }
    assert _post_gate_stage_badge("canary_soak", stage_labels=cfg) == (
        "canary_soak",
        "灰度观察",
        "stage-tone-ready stage-canary-soak",
        "灰度观察窗",
    )
    assert _post_gate_stage_badge("v2_evolution", stage_labels=cfg) == (
        "v2_evolution",
        "下期演进",
        "stage-tone-goal stage-v2-evolution",
        "下期演进（v2_evolution）",
    )
    assert _post_gate_stage_badge("quick_note", stage_labels=cfg) == (
        "quick_note",
        "快速跟进",
        "stage-custom stage-quick-note",
        "快速跟进（quick_note）",
    )

    # XSS / class injection probes never leak unsafe tokens into CSS classes
    mal_stage = '<script>alert(1)</script>" onmouseover="x'
    _, m_lbl, m_cls, _ = _post_gate_stage_badge(
        mal_stage,
        stage_labels={mal_stage: {"label": "<b>Bad</b>", "tone": 'ready" onclick="alert(1)'}},
    )
    assert m_lbl == "<b>Bad</b>"
    assert m_cls == "stage-custom"
    # Reserved stage class names cannot be spoofed by untrusted stage keys
    _, _, spoof_cls, _ = _post_gate_stage_badge("tone_ready")
    assert spoof_cls == "stage-custom"


def test_goal_catalog_stage_labels_merge_without_cache_pollution(tmp_path: Path) -> None:
    raw_cat = {
        "version": "v1",
        "gate_label": "发布准入进度",
        "stage_labels": {
            "canary": {"label": "灰度验证", "tooltip": "默认灰度提示", "tone": "ready"},
            "next_wave": "下期规划",
        },
        "groups": [
            {
                "id": "G1",
                "code": "CORE",
                "name": "核心能力",
                "nodes": [
                    {"id": "CORE-01", "code": "CORE-01", "kind": "result", "weight": 10, "earned": 5, "outcome": "核心达标"}
                ],
            }
        ],
        "post_gate_gaps": [
            {"id": "PG-1", "code": "PG-1", "title": "灰度观测", "stage": "canary", "summary": "观察指标"},
            {"id": "PG-2", "code": "PG-2", "title": "二期演进", "stage": "next_wave", "summary": "长期规划"},
        ],
    }
    parsed = parse_goal_catalog(raw_cat)
    assert parsed.stage_labels == {
        "canary": {"label": "灰度验证", "tooltip": "默认灰度提示", "tone": "ready"},
        "next_wave": {"label": "下期规划"},
    }
    assert parsed.to_summary_dict()["stage_labels"] == parsed.stage_labels

    bare = _init_catalog_repo(tmp_path, raw_cat)
    spec_base = ProjectSpec(
        project_id="proj-a",
        provider="local",
        host="localhost",
        repository_id="local/a",
        repository_slug="local/a",
        default_branch="main",
        adapter="generic.v1",
        config={"verify": {"repo_path": str(bare)}, "goal_catalog": {"repo_relpath": "docs/catalog.json"}},
    )
    spec_override = ProjectSpec(
        project_id="proj-b",
        provider="local",
        host="localhost",
        repository_id="local/b",
        repository_slug="local/b",
        default_branch="main",
        adapter="generic.v1",
        config={
            "verify": {"repo_path": str(bare)},
            "goal_catalog": {
                "repo_relpath": "docs/catalog.json",
                "stage_labels": {
                    "canary": {"tone": "goal"},  # Partial override preserves catalog label/tooltip
                    "extra_stage": {"label": "项目专属阶段", "tone": "ready"},
                },
            },
        },
    )

    cat_a = load_project_goal_catalog(spec_base)
    cat_b = load_project_goal_catalog(spec_override)
    cat_a_again = load_project_goal_catalog(spec_base)
    assert cat_a is not None and cat_b is not None and cat_a_again is not None
    assert cat_a.stage_labels["canary"] == {"label": "灰度验证", "tooltip": "默认灰度提示", "tone": "ready"}
    assert "extra_stage" not in cat_a.stage_labels
    assert cat_b.stage_labels["canary"] == {"label": "灰度验证", "tooltip": "默认灰度提示", "tone": "goal"}
    assert cat_b.stage_labels["extra_stage"] == {"label": "项目专属阶段", "tone": "ready"}
    # Cache for proj-a remains completely unpolluted
    assert cat_a_again.stage_labels == cat_a.stage_labels


def test_generic_ui_renders_domain_neutral_html_xss_escaped_and_strict_csp(tmp_path: Path) -> None:
    app = ControlPlaneApp(StateDB(tmp_path / "neutral_ui.sqlite3"))
    inline_cat = {
        "version": "v1",
        "gate_label": "交付准入进度",
        "stage_labels": {
            "canary_soak": {"label": "灰度试跑", "tooltip": "灰度观察 48h", "tone": "ready"},
            "phase_two": {"label": "二期演进", "tooltip": "后续演进池", "tone": "goal"},
            '<img src=x onerror="alert(1)">': {
                "label": "<script>alert('lbl')</script>",
                "tooltip": 'tip" onmouseover="alert(2)',
                "tone": 'goal" onclick="alert(3)',
            },
        },
        "groups": [
            {
                "id": "G1",
                "code": "CORE",
                "name": "主干能力",
                "nodes": [
                    {"id": "CORE-01", "code": "CORE-01", "kind": "result", "weight": 20, "earned": 10, "outcome": "核心稳定"}
                ],
            }
        ],
        "post_gate_gaps": [
            {"id": "G-PG", "code": "PG-00", "title": "常规跟进", "stage": "post_gate", "summary": "默认后续事项"},
            {"id": "G-CN", "code": "PG-01", "title": "灰度验证", "stage": "canary_soak", "summary": "观察稳定性"},
            {"id": "G-P2", "code": "PG-02", "title": "架构升级", "stage": "phase_two", "summary": "二期演进"},
            {"id": "G-UN", "code": "PG-03", "title": "未知阶段", "stage": "pre_live_soak", "summary": "未配置时中性回退"},
            {"id": "G-XSS", "code": "PG-04", "title": "XSS 探针", "stage": '<img src=x onerror="alert(1)">', "summary": "转义校验"},
        ],
    }
    app.projects.register(
        ProjectSpec(
            project_id="generic-app",
            provider="local",
            host="localhost",
            repository_id="local/generic-app",
            repository_slug="org/generic-app",
            default_branch="main",
            adapter="generic.v1",
            config={
                "task_display_prefixes": [{"label": "domain:core", "prefix": "CORE"}],
                "goal_catalog": {"inline": inline_cat, "require_track_label": True},
            },
        )
    )
    app.tasks.add_task("generic-app", TaskSpec(task_id="CORE-1", title="Fix bug", labels=("domain:core", "bug")))

    resp = app.dispatch("GET", "/ui/projects/generic-app")
    assert resp.status == 200
    assert resp.headers.get("Content-Security-Policy") == UI_CSP
    for h_key, h_val in UI_SECURITY_HEADERS.items():
        assert resp.headers.get(h_key) == h_val

    html = resp.raw_bytes.decode("utf-8")
    # Strict CSP: no inline styles or unescaped inline event handlers
    assert 'style="' not in html
    assert "onclick=" not in html
    assert '<img src=x onerror="alert(1)">' not in html
    assert 'tip" onmouseover="alert(2)' not in html
    assert 'goal" onclick="alert(3)' not in html
    assert '&lt;img src=x onerror=&quot;alert(1)&quot;&gt;' in html
    assert 'title="tip&quot; onmouseover=&quot;alert(2)"' in html

    # Zero leaked quant terminology in default rendered UI
    for forbidden in ("实盘", "投产后", "Go-Live", "scope:pre-live", 'class="badge gap-stage-badge stage-pre-live-soak"'):
        assert forbidden not in html

    # Neutral track selector uses scope:gate
    assert "准入门禁项 (scope:gate · 需绑定验收项)" in html
    assert "后续事项 (post-gate · 不计入本次准入)" in html

    # Declarative badges and neutral fallback render properly
    assert 'class="badge gap-stage-badge stage-post-gate" data-stage="post_gate"' in html
    assert "后续改进" in html
    assert 'class="badge gap-stage-badge stage-tone-ready stage-canary-soak" data-stage="canary_soak"' in html
    assert "灰度试跑" in html
    assert 'class="badge gap-stage-badge stage-tone-goal stage-phase-two" data-stage="phase_two"' in html
    assert "二期演进" in html
    assert 'class="badge gap-stage-badge stage-custom stage-pre-live-soak" data-stage="pre_live_soak"' in html
    assert 'title="阶段：pre_live_soak"' in html

    # Malicious stage_labels XSS payload escaped cleanly
    assert "<script>alert('lbl')</script>" not in html
    assert "&lt;script&gt;alert(&#x27;lbl&#x27;)&lt;/script&gt;" in html
    assert 'class="badge gap-stage-badge stage-custom"' in html

    # CSS defines generic stage palette classes and omits domain-specific ones
    for css_cls in (".stage-tone-ready", ".stage-tone-goal", ".stage-post-gate", ".stage-custom"):
        assert css_cls in UI_CSS
    assert ".stage-pre-live-soak" not in UI_CSS
    assert ".stage-post-go-live" not in UI_CSS
