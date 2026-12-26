"""Stop pre-merge workers without replaying a delivery that may have committed."""
from contextlib import contextmanager

from .land_recovery import SettledOperation


@contextmanager
def track_claim(lifecycle, op):
    with lifecycle.cancellation(cancel_on_stop=op.kind == "verify") as cancel:
        if op.kind in ("verify", "deliver"):
            with lifecycle.track_operation(op.claim_token, cancel, kind=op.kind):
                yield cancel
        else:
            yield cancel


def requeue_interrupted(app, op) -> SettledOperation | None:
    lifecycle = app.lifecycle
    if not lifecycle.is_requeue_signalled(op.claim_token) or lifecycle.in_commit_phase(op.claim_token):
        return None
    if app.ops.requeue_for_maintenance(op.project_id, op.operation_id, op.claim_token) is not None:
        return SettledOperation("queued", None, None)
    return None
