"""Arguments for typed dependency links and a blocked worker's explicit dependency handoff."""
import json
from pathlib import Path
from typing import Any

from ..core.errors import ValidationError
from ..core.tasks.models import RESUME_STEPS
from .client import _parse_csv_values
from .errors import UsageError


def _load_links_json(raw: str) -> list[dict[str, Any]]:
    text = raw.strip()
    if text.startswith("@"):
        path = Path(text[1:]).expanduser()
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise ValidationError(f"cannot read --dependency-links-json file {path}: {exc}") from exc
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValidationError(f"invalid JSON for --dependency-links-json: {exc}") from exc
    if not isinstance(parsed, list):
        raise ValidationError("--dependency-links-json must be a JSON array of link objects")
    return parsed


def register_typed_dependency_args(parser, *, is_update: bool = False):
    group = parser.add_argument_group("typed goal-linked dependencies and standalone justification")
    group.add_argument(
        "--acceptance-dep",
        dest="acceptance_deps",
        action="extend",
        nargs="+",
        default=None,
        help="acceptance/completion dependency task IDs (allows parallel start, gates completion)",
    )
    group.add_argument(
        "--affiliate",
        dest="affiliate_deps",
        action="extend",
        nargs="+",
        default=None,
        help="goal/anchor task IDs to affiliate with for visibility (non-gating)",
    )
    group.add_argument(
        "--optional-dep",
        dest="optional_deps",
        action="extend",
        nargs="+",
        default=None,
        help="optional companion task IDs tracked under this task (non-gating)",
    )
    group.add_argument(
        "--dependency-links-json",
        dest="dependency_links_json",
        default=None,
        help="JSON array (or @file) of typed dependency links (acceptance, conditional, affiliation, optional)",
    )
    group.add_argument(
        "--standalone-reason",
        dest="standalone_reason",
        default=None,
        help="explicit rationale justifying a standalone task outside goal anchors",
    )
    if is_update:
        group.add_argument(
            "--clear-dependency-links",
            action="store_true",
            help="remove all typed dependency_links",
        )
        group.add_argument(
            "--clear-standalone-reason",
            action="store_true",
            help="clear standalone_reason",
        )


def add_typed_dependency_fields(args, payload: dict[str, Any]) -> None:
    clear_links = bool(getattr(args, "clear_dependency_links", False))
    raw_json = getattr(args, "dependency_links_json", None)
    acc_deps = getattr(args, "acceptance_deps", None)
    aff_deps = getattr(args, "affiliate_deps", None)
    opt_deps = getattr(args, "optional_deps", None)
    has_any_link_arg = any(v is not None for v in (raw_json, acc_deps, aff_deps, opt_deps))
    if clear_links and has_any_link_arg:
        raise UsageError("cannot combine --clear-dependency-links with typed link flags")
    if clear_links:
        payload["dependency_links"] = []
    elif has_any_link_arg:
        links: list[dict[str, Any]] = []
        if raw_json is not None:
            links.extend(_load_links_json(raw_json))
        for tid in _parse_csv_values(acc_deps):
            links.append({"task_id": tid, "kind": "acceptance"})
        for tid in _parse_csv_values(aff_deps):
            links.append({"task_id": tid, "kind": "affiliation"})
        for tid in _parse_csv_values(opt_deps):
            links.append({"task_id": tid, "kind": "optional"})
        payload["dependency_links"] = links

    clear_standalone = bool(getattr(args, "clear_standalone_reason", False))
    standalone = getattr(args, "standalone_reason", None)
    if clear_standalone and standalone is not None:
        raise UsageError("cannot combine --clear-standalone-reason with --standalone-reason")
    if clear_standalone:
        payload["standalone_reason"] = None
    elif standalone is not None:
        payload["standalone_reason"] = standalone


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
