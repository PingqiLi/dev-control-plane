"""Read the bounded flow projection only for explicit progress requests."""
import time

from dcp.core.errors import ValidationError
from dcp.pipeline.rework_evidence import DEFECT_ACTOR_PREFIX, defect_binding, read_rework_facts
from dcp.pipeline.rework_metrics import summarize_flow


def project_flow(db, pid, records, *, now, **limits):
    tasks = {t.task_id: t for t in records if t.project_id == pid and t.state != "cancelled"}
    facts = read_rework_facts(db, pid, tasks, {}, now=now, include_flow=True, **limits)
    return summarize_flow(facts.values(), now=now)


def public_progress(db, pid, records, data):
    data.pop("_task_alignment", None)
    data["rework_metrics"]["flow_7d"] = project_flow(db, pid, records, now=time.time())
    return data


def append_note(board, pid, tid, body, principal):
    """Only an authenticated project operator can classify a rejection for measurement."""
    actor = principal.name
    kind = body.get("kind", "note")
    if kind == "defect_ref":
        # The no-auth local principal has only the requested tasks:write scope.
        principal.require("projects:write", pid)
        if not defect_binding(body.get("text")):
            raise ValidationError("defect_ref requires commit_sha, finding_id and check_ref or guard_test with card_version")
        actor = DEFECT_ACTOR_PREFIX + principal.name
    return board.append_task_note(pid, tid, text=body.get("text"), kind=kind, actor=actor)
