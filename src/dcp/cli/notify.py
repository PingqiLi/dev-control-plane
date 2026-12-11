"""Inspect the operator outbox and exchange receipts with an external pull relay."""

from urllib.parse import quote, urlencode


def register_notify_commands(sub, add_project_arg):
    commands = sub.add_parser("notify", help="operator notification outbox").add_subparsers(
        dest="action", required=True
    )
    add_project_arg(commands.add_parser("status", help="show relay health and queue counts"))
    listing = commands.add_parser("list", help="list notifications")
    add_project_arg(listing)
    listing.add_argument("--task-id")
    listing.add_argument("--state")
    listing.add_argument("--limit", type=int, default=50)
    test = commands.add_parser("test", help="render or enqueue a test notification")
    add_project_arg(test)
    test.add_argument("--dry-run", action="store_true")
    test.add_argument("--headline")
    test.add_argument("--reason")
    claim = commands.add_parser("claim", help="lease pending notifications for delivery")
    claim.add_argument("--project", action="append", dest="project_ids")
    claim.add_argument("--relay-id", required=True)
    claim.add_argument("--limit", type=int, default=10)
    claim.add_argument("--lease-seconds", type=float, default=60)
    for action in ("settle", "reconcile"):
        receipt = commands.add_parser(action, help=f"{action} a delivery receipt")
        receipt.add_argument("--id", required=True)
        outcomes = ["submitted", "uncertain", "failed"]
        if action == "settle":
            receipt.add_argument("--claim-token", required=True)
            receipt.add_argument("--retry-after-seconds", type=float)
            outcomes.append("retry")
        receipt.add_argument("--outcome", choices=outcomes, required=True)
        receipt.add_argument("--external-id", required=action == "reconcile")
        receipt.add_argument("--provider-id")
        receipt.add_argument("--http-status", type=int)
        receipt.add_argument("--error")


def run_notify_command(args, *, client, emit, resolve_project_id):
    root = "/v1/operator-notifications"
    action = args.action
    if action in ("status", "list"):
        params = {k: v for k in ("task_id", "state", "limit") if (v := getattr(args, k, None)) is not None}
        if args.project:
            params["project_id"] = args.project
        path = root + ("/health" if action == "status" else "")
        emit(client.request("GET", path + ("?" + urlencode(params) if params else "")))
    else:
        path = f"{root}/{action}"
        if action == "test":
            fields = ("headline", "reason", "dry_run")
            body = {"project_id": resolve_project_id(args, client)}
        elif action == "claim":
            fields = ("project_ids", "relay_id", "limit", "lease_seconds")
            body = {}
        else:
            path = f"{root}/{quote(args.id, safe='')}/{action}"
            fields = ("outcome", "claim_token", "external_id", "provider_id", "http_status", "error", "retry_after_seconds")
            body = {}
        body.update({k: v for k in fields if (v := getattr(args, k, None)) is not None})
        emit(client.request("POST", path, body))
    return 0
