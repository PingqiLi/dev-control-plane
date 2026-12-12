"""Wire format for scoped task selection, shared by local and HTTP clients."""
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
