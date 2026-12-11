"""Server-rendered TaskBoard UI and embedded assets."""

from __future__ import annotations

from .board import build_live_board_state, render_board_page
from .cards import render_attention_section, render_filter_controls, render_task_groups
from .chrome import (
    _render_portal_nav_bar,
    render_error_page,
    render_modals,
    render_sidebar_and_cross_project,
)
from .common import (
    _AGY_ERROR_TAIL_RE,
    _CHECKLIST_ITEM_RE,
    _HARNESS_DISPLAY_LABELS,
    _INLINE_MD_TOKEN_RE,
    _JSON_BLOB_RE,
    _PREFIX_TOKEN_RE,
    _TECH_NOISE_AUTH_RE,
    _TECH_NOISE_QUOTA_RE,
    _TECH_NOISE_RAW_RE,
    _TECH_NOISE_SESSION_RE,
    _TECH_NOISE_TIMEOUT_RE,
    _TID_CODE_PREFIX_RE,
    _TITLE_CODE_PREFIX_RE,
    _TRACEBACK_TAIL_RE,
    UI_CSP,
    UI_SECURITY_HEADERS,
    _build_lease_acquired_map,
    _classify_task_bucket,
    _clean_display_title,
    _clean_inline_markdown,
    _dedupe_notes,
    _esc,
    _extract_catalog_prefixes,
    _extract_manual_hint,
    _fmt_age,
    _fmt_bytes,
    _fmt_duration_compact,
    _fmt_duration_minutes,
    _fmt_elapsed_short,
    _format_harness_label,
    _has_raw_tech_noise,
    _humanize_op_error,
    _humanize_op_stage,
    _humanize_task_hint,
    _id_already_has_prefix,
    _local_short_id,
    _plain_task_display_id,
    _post_gate_stage_badge,
    _priority_badge,
    _project_task_ui,
    _render_safe_inline_md,
    _render_single_id,
    _resolve_active_assignee,
    _resolve_active_claimed_at,
    _resolve_task_prefix,
    _safe_http_url,
    _truncate_text,
)
from .compound import compound_nav_counts, render_compound_inner_html, render_compound_panel
from .delivery import (
    StatusReviewPanelResult,
    render_delivery_panel,
    render_status_and_review_panel,
)
from .details import render_task_details_html
from .project_logo import (
    ProjectLogo,
    clear_project_logo_cache,
    project_logo_url,
    resolve_project_logo,
)
from .scorecard import (
    ProgressPanelResult,
    _format_completion_summary_for_display,
    _render_acceptance_records,
    _render_goal_scorecard,
    _scorecard_followup,
    _scorecard_issue_links,
    _scorecard_node,
    _scorecard_section,
    render_progress_panel,
)

from .static import APP_JS, ASSETS, CLOCK_JS, asset_url

UI_CSS = "\n".join(ASSETS[name].data.decode() for name in ("app.css", "dag.css", "settings.css"))
# CI also validates a combined artifact. Install the shared clock before both consumers.
UI_JS = (CLOCK_JS + ASSETS["dag.js"].data + APP_JS).decode()

__all__ = [
    "ASSETS",
    "asset_url",
    "UI_CSP",
    "UI_CSS",
    "UI_JS",
    "UI_SECURITY_HEADERS",
    "ProgressPanelResult",
    "ProjectLogo",
    "StatusReviewPanelResult",
    "build_live_board_state",
    "clear_project_logo_cache",
    "project_logo_url",
    "resolve_project_logo",
    "render_attention_section",
    "render_board_page",
    "compound_nav_counts",
    "render_compound_inner_html",
    "render_compound_panel",
    "render_delivery_panel",
    "render_error_page",
    "render_filter_controls",
    "render_progress_panel",
    "render_status_and_review_panel",
    "render_task_details_html",
    "render_task_groups",
]
