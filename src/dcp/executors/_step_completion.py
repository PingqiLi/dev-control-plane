"""Report completed lanes from their workers, independent of submission order."""
import logging

_LOG = logging.getLogger(__name__)


def run_step(execute, on_step_complete, *args, **kwargs):
    step, size = execute(*args, **kwargs)
    if on_step_complete is not None and not step.cached:
        try:
            on_step_complete(step)
        except Exception:
            _LOG.warning("Failed to report completion of lane %s", step.name, exc_info=True)
    return step, size
