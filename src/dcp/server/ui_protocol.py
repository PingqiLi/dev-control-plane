"""The private v1 contract carries display data, never commands or HTTP requests."""
from __future__ import annotations

import re

PROTOCOL = 1
ASSET_NAMES = frozenset(("app.js", "app.css", "settings.js", "settings.css", "dag.js",
                         "dag.css", "theme.js", "favicon.png", "apple-touch-icon.png"))
_BOARD = "active_project tasks progress ready_next_ids operations acceptance_status pre_land_status board_revision patrol_enabled patrol_state now"
_FIELDS = {
    "info": "",
    "asset": "name",
    "board": _BOARD + " projects health portal_url portal_label user_login sync_status notify_health scorecard_group scorecard_category selected_task group_by selected_milestone compound_overview initial_view",
    "live": _BOARD,
    "detail": "t active_pid task_state_map goal_catalog tasks_by_id node_code_by_id human_signoff_ids status_label now description_info issue_body_info lease_acquired_by_tid pre_land_review_enabled bottlenecks a2a_messages task_notifications scored_catalog",
    "compound": "overview active_pid ts_now",
    "settings": "data section permissions",
    "system": "data",
    "error": "status title message portal_url portal_label",
}
FIELDS = {key: frozenset(value.split()) for key, value in _FIELDS.items()}
_PRIVATE = re.compile(r"(?:^|[_-])(?:token|secret|password|passwd|credential|credentials|authorization|cookie|api[_-]?key|private[_-]?key)$", re.I)
_OMIT = {"headers", "env", "environment", "repo_path", "source_repo_path", "db_path",
         "auth_config", "auth", "webhook_secrets", "harnesses", "argv"}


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


def request_for(method, data):
    validate(method, data)
    return {"protocol": PROTOCOL, "method": method, "data": _display(data)}
