"""Hold only request-local scheduling hints across candidate and merge planning."""
from contextlib import contextmanager
from dataclasses import dataclass

from ..core.contracts import RunSpec, VerificationResult
from ..core.test_failures import active_failure_boost, load_open_failure_files
from ..core.test_timings import FileTimings, LaneHint, active_file_timings, active_lane_history, load_file_timings
from .verification_reuse import previous_targeted_lanes


@dataclass
class PlanningSnapshot:
    """Resolved commands and their environments stay private to this delivery."""
    plan: RunSpec | None = None
    timings: FileTimings | None = None
    history: tuple[LaneHint, ...] | None = None

    def for_projection(self, candidate: VerificationResult) -> "PlanningSnapshot":
        # Preserve intact groups when coverage grows, even on a task's first run.
        lanes = tuple(LaneHint(s.name, s.argv, s.passed) for s in candidate.steps)
        return PlanningSnapshot(timings=self.timings, history=lanes)

    @contextmanager
    def activate(self, db, project_id, commit_sha, aggregate_key, mode):
        with db.read() as conn:
            if self.timings is None:
                self.timings = {
                    family: load_file_timings(conn, project_id, lane_family=family, exclude_commit_sha=commit_sha)
                    for family in ("fast", "integration")
                }
            # Failure priority can change which tests fit a selection cap.
            # Always reselect against current failures on the projected tree.
            boost = load_open_failure_files(conn, project_id)
        if self.history is None:
            self.history = previous_targeted_lanes(db, project_id, aggregate_key) if mode == "targeted" else ()
        history_token = active_lane_history.set(self.history)
        timing_token = active_file_timings.set(self.timings)
        boost_token = active_failure_boost.set(boost)
        try:
            yield
        finally:
            active_failure_boost.reset(boost_token)
            active_file_timings.reset(timing_token)
            active_lane_history.reset(history_token)
