"""Public interface for compound collection, card projection and governance."""
from __future__ import annotations

from .cards import (
    COMPOUND_CARD_STATUSES, CompoundCard, clear_compound_card_cache, is_narrow_compound_path,
    load_compound_cards, match_compound_cards_for_task, parse_compound_card_markdown,
    preview_compound_match, project_task_compound_context, project_task_compound_lessons, scan_compound_card_drift,
)
from .catalog import (
    build_rework_compound_prompt, build_solution_catalog, compound_review_config,
    format_solution_catalog_entry, load_reviewer_solution_catalog,
)
from .state import (
    COMPOUND_KV_KEY, COMPOUND_KV_NAMESPACE, COMPOUND_SCHEMA_VERSION, COMPOUND_TELEMETRY_KV_KEY,
    compute_proposal_id, load_compound_state, load_compound_telemetry, load_task_receipts, record_compound_injection_receipt,
)
from .cadence import (
    COMPOUND_DISTILL_SCHEMA, build_compound_distill_dossier, build_compound_distill_schema,
    collect_compound_evidence, evaluate_compound_triggers, validate_compound_distill_report,
)
from .governance import (
    adopt_compound_proposal, backfill_compound_proposal_summaries, build_compound_global_overview,
    build_compound_status_view, card_acceptance_criteria, collect_compound_signals, create_compound_curate_task,
    dismiss_compound_proposal, drain_pending_compound_governance, record_compound_distill_run,
)
