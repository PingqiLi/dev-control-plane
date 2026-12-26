"""The private v1 contract carries display data, never commands or HTTP requests."""
from __future__ import annotations

import re

from ..core.verification_evidence import verification_summary

PROTOCOL = 1
ASSET_NAMES = frozenset(("app.js", "app.css", "settings.js", "settings.css", "dag.js",
                         "dag.css", "theme.js", "favicon.png", "apple-touch-icon.png"))
_BOARD = "active_project tasks progress ready_next_ids operations acceptance_status pre_land_status board_revision patrol_enabled patrol_state now"
_FIELDS = {
    "info": "",
    "asset": "name",
    "board": _BOARD + " projects health portal_url portal_label user_login sync_status notify_health scorecard_group scorecard_category selected_task group_by selected_milestone compound_overview initial_view",
    "live": _BOARD,
    "detail": "t active_pid task_state_map goal_catalog tasks_by_id node_code_by_id human_signoff_ids status_label now description_info issue_body_info lease_acquired_by_tid pre_land_review_enabled bottlenecks a2a_messages owner_runtime task_notifications scored_catalog",
    "compound": "overview active_pid ts_now",
    "settings": "data section permissions",
    "system": "data",
    "error": "status title message portal_url portal_label",
}
FIELDS = {key: frozenset(value.split()) for key, value in _FIELDS.items()}
_PRIVATE = re.compile(r"(?:^|[_-])(?:token|secret|password|passwd|credential|credentials|authorization|cookie|api[_-]?key|private[_-]?key)$", re.I)
_OMIT = {"headers", "env", "environment", "repo_path", "source_repo_path", "db_path",
         "auth_config", "auth", "webhook_secrets", "argv"}


class RPCError(Exception):
    """Protocol or availability failure; never include render arguments in diagnostics."""


def validate(method, data):
    if not isinstance(method, str) or method not in FIELDS or not isinstance(data, dict) or data.keys() - FIELDS[method]:
        raise RPCError("unsupported render request")
    if method == "asset" and data.get("name") not in ASSET_NAMES:
        raise RPCError("unknown UI asset")


def _display(value):
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            field = str(key).lower()
            if field in _OMIT or _PRIVATE.search(field):
                continue
            if field == "cmd":
                # Only the executable basename is displayed by the empty-project hint.
                item = [str(item[0]).rsplit("/", 1)[-1]] if isinstance(item, (tuple, list)) and item else []
            result[key] = _display(item)
        return result
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    if isinstance(value, (tuple, list)):
        return [_display(item) for item in value]
    return value


def _pick(record, names):
    if not isinstance(record, dict):
        return {}
    return {name: record[name] for name in names.split() if name in record}


def _project(project):
    """Forward only the configuration used by navigation, forms and delivery labels."""
    if not project:
        return project
    result = _pick(project, "project_id provider repository_slug default_branch adapter state ui_summary "
                            "ui_logo_url has_compound_content")
    if project.get("path_capabilities"):
        result["path_capabilities"] = _pick(project["path_capabilities"], "mode automatic_delivery parallel_paths instruction")
    config = project.get("config") or {}
    display = _pick(config, "delivery_mode task_display_prefixes milestone_views")
    for section, names in (
        ("merge", "local_only migration_prefixes frozen_migration_prefixes serialized_path_prefixes target_branch"),
        ("compound", "enabled"),
        ("github_sync", "auto_close_on_complete"),
        ("goal_catalog", "scoring progress_mode gate_scope_labels gate_track_label non_gate_labels "
                         "stage_labels require_track_label require_category_label"),
    ):
        if config.get(section):
            display[section] = _pick(config[section], names)
            if section == "goal_catalog" and not display[section]:
                display[section]["enabled"] = True
    verify = config.get("verify") or {}
    display["verify"] = _pick(verify, "migration_prefixes")
    display["verify"]["commands"] = [_pick(cmd, "name cmd") for cmd in verify.get("commands", [])]
    pre = _pick(config.get("review"), "pre_land")
    display["review"] = {"pre_land": _pick(pre.get("pre_land"), "mode")}
    return {**result, "config": display}


def _operation(operation):
    row = _pick(operation, "operation_id aggregate_key kind state lock_key worker_id attempt_worker "
                           "attempt_started created_at updated_at error")
    if operation.get("path_progress"):
        row["path_progress"] = _pick(operation["path_progress"], "status started_at retries path holder files")
    row["payload"] = _pick(operation.get("payload"), "task_id commit_sha commit_message changed_files")
    result = operation.get("result") or {}
    row["result"] = _pick(result, "status mode skipped is_authoritative_ci")
    row["result"].update(verification_summary(operation))
    row["result"]["merge"] = _pick(result.get("merge"), "commit_subject")
    row["result"]["catalog_governance"] = _pick(result.get("catalog_governance"), "authorized reason")
    attestation = result.get("skip_ci_attestation") or {}
    row["result"]["skip_ci_attestation"] = {"prior_verify": _pick(attestation.get("prior_verify"), "status")}
    session = (operation.get("authority") or {}).get("task_session_at_submit")
    if session:
        row["authority"] = {"task_session_at_submit": _pick(session, "current harness thread")}
    return row


def request_for(method, data):
    validate(method, data)
    if method in ("board", "live"):
        data = dict(data)
        if "active_project" in data:
            data["active_project"] = _project(data["active_project"])
        if "projects" in data:
            data["projects"] = [_project(p) for p in data["projects"]]
        if "operations" in data:
            data["operations"] = [_operation(o) for o in data["operations"]]
    return {"protocol": PROTOCOL, "method": method, "data": _display(data)}
