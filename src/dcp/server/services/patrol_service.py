from __future__ import annotations

import time

from dcp.core.projects import is_patrol_enabled
from dcp.pipeline.patrol import PATROL_AGGREGATE_KEY


def record_patrol_event(app, project_id, *, reason):
    return maybe_trigger_event_patrol(app, project_id, reason=reason, new_event=True)


def maybe_trigger_event_patrol(app, project_id, *, reason, new_event=False, now=None):
    project = app.projects.get(project_id)
    if project.state != "active" or not is_patrol_enabled(project.spec.config):
        return False
    seq = (app.db.bump_patrol_event_seq(project_id, reason=reason) if new_event
           else app.db.get_patrol_event_seq(project_id))
    ts = time.time() if now is None else now
    with app.db.read() as conn:
        previous = conn.execute("SELECT updated_at FROM kv_state WHERE project_id=? AND namespace='patrol' AND key='health'",
                                (project_id,)).fetchone()
    debounce = project.spec.config["patrol"].get("debounce_seconds", 180)
    _, created = app.ops.submit(
        project_id=project_id, operation_id=f"patrol:event:{seq}",
        aggregate_key=PATROL_AGGREGATE_KEY, kind="patrol", payload={}, authority={"source": "event", "reason": reason},
        available_at=max(ts, (previous[0] if previous else 0) + debounce), now=ts,
    )
    return created
