"""Pure rendering entry points for private UI releases. No HTTP or database access."""
from base64 import b64encode

from .board import build_live_board_state, render_board_page
from .chrome import render_error_page
from .compound import render_compound_inner_html
from .details import render_task_details_html
from .settings import render_settings, render_system
from .static import ASSETS
from .task_tree import GoalNavigation


def _detail(*, goal_catalog=None, tasks_by_id=None, **data):
    navigation = GoalNavigation(goal_catalog, tasks_by_id or {})
    data["human_signoff_ids"] = set(data.get("human_signoff_ids") or ())
    return render_task_details_html(navigation=navigation, **data)


def _asset(name):
    asset = ASSETS[name]
    return {"version": asset.version, "data": b64encode(asset.data).decode("ascii")}


_RENDER = {"board": render_board_page, "live": build_live_board_state, "detail": _detail,
           "compound": render_compound_inner_html, "settings": render_settings,
           "system": render_system, "error": render_error_page, "asset": _asset}


def render(method, data):
    if method == "info":
        return {"protocol": 1, "assets": {name: asset.version for name, asset in ASSETS.items()}}
    if method in ("board", "live"):
        data = {**data, "ready_next_ids": set(data["ready_next_ids"])}
    return _RENDER[method](**data)
