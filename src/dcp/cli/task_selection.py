"""Wire format for scoped task selection and read-only goal orchestration queries."""
from urllib.parse import quote, urlencode

from .client import _parse_csv_values


def register_selection(parser):
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--label", dest="match_labels", action="append", help="require label (repeatable)")
    parser.add_argument("--exclude-label", dest="avoid_labels", action="append", help="exclude label (repeatable)")
    parser.add_argument("--env", dest="env_tag", help="shorthand for --label env:<tag>")
    parser.add_argument("--exclude-env", action="append", help="shorthand for --exclude-label env:<tag>")
    parser.add_argument("--milestone", help="restrict candidates to a configured milestone ID")
    parser.add_argument("--anchor", action="append", help="goal task and its upstream dependencies (repeatable)")
    parser.add_argument("--scope-label", action="append", help="include supplemental goal label (repeatable)")
    parser.add_argument("--scope-exclude-label", action="append", help="exclude from supplemental labels only")


def register_selection_commands(subparsers, add_project_arg):
    t_next = subparsers.add_parser("next", help="select ready tasks under the project scheduling and reservation policy")
    add_project_arg(t_next)
    register_selection(t_next)

    t_orch = subparsers.add_parser(
        "orchestrate",
        help="show read-only live goal orchestration view, blockers, owners, next actions, and end-state gaps",
    )
    add_project_arg(t_orch)
    t_orch.add_argument("--milestone", help="restrict orchestration view to a configured milestone ID")
    t_orch.add_argument("--anchor", action="append", help="ad-hoc goal anchor task ID (repeatable)")
    t_orch.add_argument("--scope-label", action="append", help="include supplemental goal label (repeatable)")
    t_orch.add_argument("--scope-exclude-label", action="append", help="exclude from supplemental labels only")
    t_orch.add_argument(
        "--shadow-compare",
        action="store_true",
        help="compare legacy depends_on-only closure against typed/diagnosed closure (strictly read-only)",
    )


def selection_query(args):
    query = {"limit": str(args.limit)}
    if args.env_tag:
        query["env"] = args.env_tag.strip()
    if args.milestone is not None:
        query["milestone"] = args.milestone.strip()
    for key, values in (("exclude_env", args.exclude_env), ("label", args.match_labels),
                        ("exclude_label", args.avoid_labels), ("anchor", args.anchor),
                        ("scope_label", args.scope_label), ("scope_exclude_label", args.scope_exclude_label)):
        if values is not None:
            query[key] = ",".join(_parse_csv_values(values))
    return query


def orchestration_url(pid: str, args) -> str:
    query: dict[str, str] = {}
    if getattr(args, "milestone", None) is not None:
        query["milestone"] = args.milestone.strip()
    for key, attr in (("anchor", "anchor"), ("scope_label", "scope_label"), ("scope_exclude_label", "scope_exclude_label")):
        values = getattr(args, attr, None)
        if values is not None:
            query[key] = ",".join(_parse_csv_values(values))
    if getattr(args, "shadow_compare", False):
        query["shadow_compare"] = "true"
    suffix = f"?{urlencode(query)}" if query else ""
    return f"/v1/projects/{quote(pid, safe='')}/goals/orchestration{suffix}"
