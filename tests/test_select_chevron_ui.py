"""Regression tests for unified <select> dropdown chevrons and collapsible drawer/summary alignment."""

from __future__ import annotations

import re
from pathlib import Path

from dcp.core.db import StateDB
from dcp.core.projects import ProjectSpec
from dcp.core.tasks import TaskSpec
from dcp.server.app import ControlPlaneApp
from dcp.server.ui import (
    ASSETS,
    UI_CSP,
    UI_CSS,
    UI_SECURITY_HEADERS,
    render_board_page,
    render_compound_inner_html,
    render_task_details_html,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_CSS_PATH = REPO_ROOT / "src" / "dcp" / "server" / "ui" / "assets" / "modules" / "select_drawer_polish.css"


def _extract_css_block(css: str, selector_snippet: str) -> str:
    idx = css.find(selector_snippet)
    assert idx != -1, f"Selector snippet not found in CSS: {selector_snippet!r}"
    brace_open = css.find("{", idx)
    assert brace_open != -1
    depth = 0
    for pos in range(brace_open, len(css)):
        ch = css[pos]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return css[brace_open + 1 : pos]
    raise AssertionError(f"Unclosed CSS block for {selector_snippet!r}")


def test_modular_css_loaded_into_settings_css_and_ui_css_with_strict_csp() -> None:
    module_css = MODULE_CSS_PATH.read_text(encoding="utf-8")
    settings_css = ASSETS["settings.css"].data.decode("utf-8")

    # Modular asset loader appends modules/*.css to ASSETS["settings.css"] (and thus UI_CSS)
    assert module_css.strip() in settings_css
    assert module_css.strip() in UI_CSS
    assert settings_css.index("/* Unified <select> dropdown chevrons") > settings_css.index(".settings-page")

    # Balanced braces sanity check on module CSS
    assert module_css.count("{") == module_css.count("}") and module_css.count("{") > 10

    # Strict CSP compatibility: every CSS url(...) must be inline data:image/svg+xml (no external fetches)
    assert "img-src 'self' data:" in UI_CSP
    assert "@import" not in module_css
    css_urls = re.findall(r"url\(([^)]+)\)", module_css)
    assert len(css_urls) >= 3
    for raw_url in css_urls:
        stripped = raw_url.strip().strip("\"'")
        assert stripped.startswith("data:image/svg+xml,"), f"Non-inline-SVG URL in CSS: {raw_url}"
        svg_payload = stripped.removeprefix("data:image/svg+xml,")
        assert "#" not in svg_payload, f"Unescaped '#' in inline SVG data URI: {svg_payload}"
        assert "%3Csvg" in svg_payload and "%3Cpath" in svg_payload


def test_unified_select_chevron_styling_dark_mode_forced_colors_and_no_double_chevron() -> None:
    module_css = MODULE_CSS_PATH.read_text(encoding="utf-8")

    # Unified selector covers select.select-input, select.text-input, and desktop filter popover select
    select_block = _extract_css_block(
        UI_CSS,
        "select.select-input,\nselect.text-input,\n.filter-popover-body select.filter-select",
    )
    assert "appearance: none;" in select_block
    assert "-webkit-appearance: none;" in select_block
    assert "-moz-appearance: none;" in select_block
    assert "padding-right: 34px;" in select_block
    assert "padding-inline-end: 34px;" in select_block
    assert "background-image: var(--dcp-select-chevron);" in select_block
    assert "background-position: right 12px center;" in select_block
    assert "background-repeat: no-repeat;" in select_block
    assert "background-size: 12px 12px;" in select_block

    # Suppress Chromium 135+ CustomizableSelect ::picker-icon and legacy ::-ms-expand in separate blocks
    picker_block = _extract_css_block(UI_CSS, "select.select-input::picker-icon")
    assert "display: none;" in picker_block
    ms_expand_block = _extract_css_block(UI_CSS, "select.select-input::-ms-expand")
    assert "display: none;" in ms_expand_block

    # Light + Dark + System-Dark chevron SVG stroke colors defined
    root_block = _extract_css_block(module_css, ":root {")
    assert "--dcp-select-chevron: url(\"data:image/svg+xml," in root_block
    assert "stroke='%2358606e'" in root_block

    dark_attr_block = _extract_css_block(
        module_css,
        ':root[data-theme="dark"],\n:root[data-theme="system"][data-system-scheme="dark"]',
    )
    assert "stroke='%239ca3af'" in dark_attr_block

    prefers_dark_block = _extract_css_block(module_css, "@media (prefers-color-scheme: dark)")
    assert ':root[data-theme="system"]' in prefers_dark_block
    assert ':root:not([data-theme="light"])' in prefers_dark_block
    assert "stroke='%239ca3af'" in prefers_dark_block

    # No double-chevron conflict on .filter-field > .filter-select: hide legacy border-triangle ::after
    filter_after_block = _extract_css_block(module_css, ".filter-field::after")
    assert "display: none;" in filter_after_block

    # Forced-colors fallback restores native arrow and removes custom background image
    forced_colors_block = _extract_css_block(module_css, "@media (forced-colors: active)")
    assert "select.select-input" in forced_colors_block
    assert "select.text-input" in forced_colors_block
    assert ".filter-popover-body select.filter-select" in forced_colors_block
    assert "appearance: auto;" in forced_colors_block
    assert "background-image: none;" in forced_colors_block


def test_drawer_and_summary_chevron_alignment_spacing_transitions_and_focus_rings() -> None:
    module_css = MODULE_CSS_PATH.read_text(encoding="utf-8")

    # Compound secondary drawer gets proper padding & working open-state rotation
    comp_sec_summary = _extract_css_block(module_css, ".compound-secondary > .collapsible-summary {")
    assert "padding: 12px 16px;" in comp_sec_summary
    comp_sec_open = _extract_css_block(module_css, ".compound-secondary[open] > .collapsible-summary::after")
    assert "rotate(45deg)" in comp_sec_open

    # Shared collapsible card summary (.infra-drawer, .goal-scorecard, .review-details)
    collapsible_after = _extract_css_block(module_css, "\n.collapsible-summary::after {")
    assert "margin-right: 4px;" in collapsible_after
    assert "transition: transform 0.14s ease;" in collapsible_after
    assert "padding: 11px 16px 11px 14px;" in _extract_css_block(module_css, "\n.review-summary {")

    # Scorecard / category progress drawer summary
    score_sum = _extract_css_block(module_css, ".score-section > summary {")
    assert "grid-template-columns: minmax(0, 1fr) auto 14px;" in score_sum
    assert "padding: 9px 14px 9px 15px;" in score_sum
    assert "transition: transform 0.14s ease;" in _extract_css_block(module_css, ".score-section > summary::after")

    # Unbound & maintenance strips keep >= 16px right padding and balanced toggle gap
    strip_sum = _extract_css_block(module_css, ".unbound-strip-summary,\n.maint-strip-summary")
    assert "padding-right: 16px;" in strip_sum
    assert "gap: 7px;" in _extract_css_block(module_css, ".unbound-toggle-hint,\n.maint-toggle-hint")

    # History drawer, detail accordion, task group, filter trigger, ms-advanced, compound tech details
    assert "padding: 6px 16px 6px 12px;" in _extract_css_block(module_css, ".history-drawer > summary {")
    assert "padding: 10px 14px;" in _extract_css_block(module_css, ".detail-accordion {")
    assert "padding: 0 12px 0 10px;" in _extract_css_block(module_css, ".filter-trigger {")
    assert "transition: transform 0.14s ease;" in _extract_css_block(module_css, ".filter-trigger::after")
    assert "rotate(-135deg)" in _extract_css_block(module_css, ".filter-popover[open] > .filter-trigger::after")
    assert "padding: 9px 14px;" in _extract_css_block(module_css, ".ms-advanced,\n.new-task-advanced")
    assert "transition: transform 0.14s ease;" in _extract_css_block(
        module_css,
        ".ms-advanced > summary::after,\n.new-task-advanced > summary::after",
    )
    assert ".compound-tech-details > summary" in module_css
    assert ".task-group > .group-summary" in module_css
    assert ".notify-head::after" in module_css

    # Focus rings inside overflow-hidden containers use negative outline-offset so they never clip
    inset_focus = _extract_css_block(
        module_css,
        ".compound-secondary > .collapsible-summary:focus-visible,\n.unbound-strip-summary:focus-visible",
    )
    assert "outline-offset: -2px;" in inset_focus

    # Reduced motion honored
    assert "@media (prefers-reduced-motion: reduce)" in module_css


def test_all_rendered_selects_match_unified_chevron_selectors_and_strict_csp(tmp_path: Path) -> None:
    app = ControlPlaneApp(StateDB(tmp_path / "chevron_ui.sqlite3"))
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="local/demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config={
                "task_display_prefixes": [{"label": "domain:core", "prefix": "CORE"}],
                "review": {"pre_land": {"enabled": True}},
            },
        )
    )
    app.tasks.add_task("demo", TaskSpec(task_id="CORE-1", title="Test select controls", labels=("domain:core",)))

    # 1. Board page response serves strict CSP and uses select-input on every <select>
    resp = app.dispatch("GET", "/ui/projects/demo")
    assert resp.status == 200
    assert resp.headers.get("Content-Security-Policy") == UI_CSP
    for h_key, h_val in UI_SECURITY_HEADERS.items():
        assert resp.headers.get(h_key) == h_val

    board_html = resp.raw_bytes.decode("utf-8")
    board_selects = re.findall(r"<select\b[^>]*>", board_html)
    assert len(board_selects) >= 6, f"Expected board + modal selects, got {len(board_selects)}"
    for tag in board_selects:
        assert 'class="' in tag
        cls = re.search(r'class="([^"]+)"', tag)
        assert cls is not None
        classes = set(cls.group(1).split())
        assert classes & {"select-input", "text-input"}, f"Uncovered <select> tag in board HTML: {tag}"

    # 2. Compound panel <select> controls (status/kind/project) all use select-input
    overview = {
        "summary": {"total_projects": 1, "enabled_projects": 1, "projects_due": []},
        "projects": [{
            "project_id": "demo",
            "enabled": True,
            "effective": {"collect": True, "distill": True, "inject_author": True, "inject_review": False},
            "config": {"auto_create_governance_tasks": False, "solutions_dir": "docs/solutions"},
            "card_health": {"active": 1, "expired": 0, "invalid": 0, "broken_anchor_count": 0},
            "card_drift": {"broken_anchor_cards": []},
            "triggers": {"due": False, "fast": {"due": False}, "slow": {"due": False}},
            "velocity": {"done_14d": 1, "done_per_active_day_14d": 1},
            "pending_proposals": [
                {"project_id": "demo", "proposal_id": "p-1", "kind": "new_card", "status": "pending", "title": "Proposal"}
            ],
            "recent_runs": [],
            "cards": [
                {"project_id": "demo", "card_id": "card-1", "status": "active", "mechanism": "Guard bounds.", "check": "Unit test", "applies_to_paths": ["src/a.py"], "verified_at": "2026-12-10", "rel_path": "docs/solutions/core/card-1.md"},
            ],
            "roi_summary": {},
        }],
        "global_proposals": [
            {"project_id": "demo", "proposal_id": "p-1", "kind": "new_card", "status": "pending", "title": "Proposal"}
        ],
        "global_runs": [],
        "global_cards": [
            {"project_id": "demo", "card_id": "card-1", "status": "active", "mechanism": "Guard bounds.", "check": "Unit test", "applies_to_paths": ["src/a.py"], "verified_at": "2026-12-10", "rel_path": "docs/solutions/core/card-1.md"},
        ],
    }
    comp_html = render_compound_inner_html(overview, active_pid="demo", ts_now=1700000100.0)
    comp_selects = re.findall(r"<select\b[^>]*>", comp_html)
    assert len(comp_selects) >= 4
    for tag in comp_selects:
        assert "select-input" in tag, f"Compound <select> missing select-input: {tag}"
    assert '<details class="compound-secondary">' in comp_html

    # 3. Task details pre-land waiver <select class="text-input"> is covered
    detail_html = render_task_details_html(
        {"task_id": "CORE-1", "title": "Test", "state": "ready", "priority": 60, "context": {}},
        active_pid="demo",
        task_state_map={"CORE-1": "ready"},
        pre_land_review_enabled=True,
    )
    detail_selects = re.findall(r"<select\b[^>]*>", detail_html)
    assert len(detail_selects) == 1
    assert 'class="text-input"' in detail_selects[0]

    # 4. Static asset endpoint serves fingerprinted settings.css containing our polish rules
    css_resp = app.dispatch("GET", "/ui/assets/settings.css")
    assert css_resp.status == 200
    assert b"select.select-input" in css_resp.raw_bytes
    assert b"--dcp-select-chevron" in css_resp.raw_bytes

    # 5. Board page links settings.css after app.css so modular overrides win cascade
    proj = {"project_id": "demo", "provider": "local", "config": {}}
    page = render_board_page(
        projects=[proj], active_project=proj, tasks=[], progress={"total": 0},
        ready_next_ids=set(), operations=[], health={"status": "ok"},
    )
    assert page.index("/ui/assets/app.css") < page.index("/ui/assets/settings.css")
