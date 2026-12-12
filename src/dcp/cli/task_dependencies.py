"""Arguments for a blocked worker's explicit dependency handoff."""
from ..core.tasks.models import RESUME_STEPS
from .client import _parse_csv_values
from .errors import UsageError


def register_dependency_handoff(parser):
    group = parser.add_argument_group("hand off a claimed task blocked by a new hard prerequisite")
    group.add_argument("--wait-for", action="append", help="add prerequisite(s) and relinquish claim (repeatable)")
    group.add_argument("--claim-token", help="active claim for --wait-for")
    group.add_argument("--expected-spec-rev", type=int, help="acknowledged spec revision for --wait-for")
    group.add_argument("--resume-step", choices=RESUME_STEPS, help="where a new claimant should resume")
    group.add_argument("--resume-commit", help="checkpoint SHA for a new claimant to inspect")
    group.add_argument("--message-id", help="associate live correspondence with the checkpoint")
    group.add_argument("--notify-on-ready", action="store_true", help="register this claim's session for a wake")


def add_dependency_handoff(args, payload):
    values = {key: getattr(args, key, None)
              for key in ("claim_token", "expected_spec_rev", "resume_step", "message_id")}
    values["commit_sha"] = getattr(args, "resume_commit", None)
    supplied = {key: value for key, value in values.items() if value is not None}
    if getattr(args, "notify_on_ready", False):
        supplied["notify_on_ready"] = True
    deps = getattr(args, "wait_for", None)
    if not deps and not supplied:
        return
    if not deps or not {"claim_token", "expected_spec_rev", "resume_step"} <= supplied.keys():
        raise UsageError("handoff requires --wait-for, --claim-token, --expected-spec-rev and --resume-step")
    if payload:
        raise UsageError("--wait-for cannot be combined with task edits")
    payload["dependency_wait"] = {**supplied, "task_ids": _parse_csv_values(deps)}
