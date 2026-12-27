"""Day-zero commands and summaries using the ordinary CLI transports."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

from ..core import ValidationError
from ..core.engine import OPERATION_STATES
from ..core.service_presence import live_service
from . import delivery_wait
from .client import (InvalidResponse, _LocalAppError, _check_origin, _default_db_path, _q,
                     _resolve_optional_project_id)
from .errors import UsageError
from .hints import command
from .output_views import add_raw_arg, format_operations_list, print_operations_text
from .runtime_paths import add_runtime_storage_args


def register(sub):
    up = sub.add_parser("up", help="start or reuse a local API, worker pool and TaskBoard")
    up.add_argument("--db", type=Path, default=argparse.SUPPRESS)
    up.add_argument("--host", default="127.0.0.1")
    up.add_argument("--port", type=int, default=8780)
    up.add_argument("--workers", type=int, default=4)
    add_runtime_storage_args(up, include_warm_pool=True, suppress_defaults=True)
    modes = up.add_mutually_exclusive_group()
    modes.add_argument("--foreground", action="store_true")
    modes.add_argument("--detach", "--background", action="store_true", help="run in the background (default)")
    up.add_argument("--json", action="store_true")
    demo = sub.add_parser("demo", help="walk through a failed and successful local delivery")
    demo.add_argument("--dir", type=Path)
    demo.add_argument("--json", action="store_true")
    demo.add_argument("--serve", action="store_true", help="start a local board for the demo")
    modes = demo.add_mutually_exclusive_group()
    modes.add_argument("--run", action="store_true")
    modes.add_argument("--setup-only", action="store_true")
    init = sub.add_parser("init", help="register this Git repository and verify its current commit")
    init.add_argument("--project")
    init.add_argument("--no-verify", action="store_true")
    init.add_argument("--verify-cmd", "--cmd", action="append", help="verification argv (shell quoting supported)")
    init.add_argument("--json", action="store_true", help="output a JSON receipt (default)")
    ops = sub.add_parser("operations", help="inspect and manage the project operation queue")
    ops_sub = ops.add_subparsers(dest="action", required=True)
    delivery_wait.register(ops_sub)
    listing = ops_sub.add_parser("list", help="list project operations")
    listing.add_argument("--project")
    listing.add_argument("--state", choices=OPERATION_STATES)
    listing.add_argument("--kind")
    listing.add_argument("--limit", type=int, default=50)
    listing.add_argument("--text", action="store_true")
    add_raw_arg(listing)
    cancel = ops_sub.add_parser("cancel", help="cancel a queued or running project operation")
    cancel.add_argument("--operation", required=True, metavar="OP_ID", help="target operation ID")
    cancel.add_argument("--project", help="target project ID (auto-inferred when omitted)")
    cancel.add_argument("--reason", help="optional cancellation reason")


def checkout_env():
    # A caller can run DCP from a Git hook. Its index, objects and worktree belong
    # to the caller's repository, never to the demo or the service it starts.
    env = os.environ.copy()
    for name in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_CONFIG"):
        env.pop(name, None)
    return env


def child_env():
    # The caller may use a source checkout with a relative PYTHONPATH.
    return {**checkout_env(), "PYTHONPATH": os.pathsep.join(
        [str(Path(__file__).resolve().parents[2]), *filter(None, sys.path)])}


def probe(url):
    try:
        with urlopen(url + "/health", timeout=0.7) as response:
            health = json.load(response)
    except (OSError, ValueError):
        return None
    if isinstance(health, dict) and health.get("status") == "ok" and "writer_epoch" in health:
        return health
    return None


def service_url(info):
    url = info.get("url")
    if not isinstance(url, str) or not url:
        return None
    try:
        _check_origin(url, "service URL")
    except ValidationError:
        return None
    return url.rstrip("/")


def up(args, emit, *, foreground=None):
    # An isolated demo leaves the port unspecified so the server can bind a free port.
    if (args.port is not None and not 1 <= args.port <= 65535) or not 0 <= args.workers <= 16:
        raise UsageError("port must be 1..65535 and workers must be 0..16")
    from ..server.http import is_loopback_host
    if not is_loopback_host(args.host):
        raise ValidationError("up requires a loopback host; use serve --auth-config for external access")
    raw_host = args.host[1:-1] if args.host.startswith("[") and args.host.endswith("]") else args.host
    host = f"[{raw_host}]" if ":" in raw_host else raw_host
    url = f"http://{host}:{args.port}" if args.port is not None else None
    db = (args.db or _default_db_path()).expanduser().resolve()
    health = probe(url) if url else None
    if url and not health:
        existing_url = service_url(live_service(db))
        if existing_url and existing_url != url:
            existing = probe(existing_url)
            if existing:
                health, url = existing, existing_url
    options = ["--db", str(db), "serve", "--host", raw_host, "--port", str(args.port or 0),
               "--workers", str(args.workers)]
    if getattr(args, "workspace_dir", None) is not None:
        options.extend(["--workspace-dir", str(args.workspace_dir)])
    if getattr(args, "capacity_db", None) is not None:
        options.extend(["--capacity-db", str(args.capacity_db)])
    if getattr(args, "warm_pool_size", None) is not None:
        options.extend(["--warm-pool-size", str(args.warm_pool_size)])

    def summary(info, state):
        receipt = {"status": state, "db": info.get("db"), "listen_url": url,
                   "ui_url": url + "/", "workers": info.get("workers"), "pid": info.get("pid"),
                   "standalone_worker": info.get("standalone_worker", False)}
        if args.json:
            emit(receipt)
            sys.stdout.flush()
        else:
            print(f"DCP {state} at {url}\nDatabase: {receipt['db']}\n"
                  f"Embedded workers: {receipt['workers']}\nTaskBoard: {url}/", flush=True)

    child = None
    if health is None:
        if args.foreground:
            return foreground(options, lambda info: summary(info, "started"))
        db.parent.mkdir(parents=True, exist_ok=True)
        log = db.parent / "up.log"
        argv = [sys.executable, "-m", "dcp", *options]
        with log.open("ab") as stream:
            child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=stream, stderr=stream,
                                     env=child_env(), start_new_session=True)
        deadline = time.monotonic() + 20
        try:
            while time.monotonic() < deadline:
                if url is None:
                    url = service_url(live_service(db))
                health = probe(url) if url else None
                if health:
                    break
                if child.poll() is not None:
                    raise ValidationError(f"serve exited with {child.returncode}; see {log}")
                time.sleep(0.1)
            if not health:
                raise ValidationError(f"serve did not become healthy at {url}; see {log}")
        finally:
            if not health and child.poll() is None:
                child.terminate()
                child.wait()
    info = health.get("service", {})
    if info.get("db") != str(db):
        raise ValidationError(f"{url} serves {info.get('db') or 'an unknown database'}; expected {db}")
    reused = child is None or info.get("pid", child.pid) != child.pid
    summary(info, "reused" if reused else "started")
    return 0


def status(args, client):
    health = client.request("GET", "/health")
    explicit = str(getattr(args, "project_id", None) or getattr(args, "project", None) or "").strip()
    pid = _resolve_optional_project_id(args, client)
    if not pid:
        return health
    try:
        project = client.request("GET", f"/v1/projects/{_q(pid)}/status")
    except (HTTPError, _LocalAppError) as exc:
        status_code = exc.code if isinstance(exc, HTTPError) else getattr(exc, "http_status", None)
        if explicit or status_code != 404:
            raise
        return {**health, "project_overview": {"project_id": pid, "registered": False}}
    counts = project["tasks"]["counts"]
    operations = project["operations"]
    url = getattr(client, "base_url", None) or service_url(live_service(client.app.db.path))
    return {**health, **project, "project_overview": {
        "project_id": pid, "registered": True, "tasks": {**dict.fromkeys(
            ("ready", "claimed", "blocked", "awaiting_acceptance", "done"), 0), **counts},
        "queued_operations": operations["queued"], "active_operations": operations["running"],
        "ui_url": f"{url}/ui/projects/{_q(pid)}" if url else None}}


def operations(args, client, pid, emit):
    if args.action == "wait-ready":
        return delivery_wait.wait_ready(args, client, pid, emit)
    if args.action == "cancel":
        op_id = str(getattr(args, "operation", "") or "").strip()
        if not op_id:
            raise UsageError("--operation must be non-empty")
        payload = {"cancel_source": "user_stop"}
        raw_reason = getattr(args, "reason", None)
        if raw_reason is not None:
            reason = str(raw_reason).strip()
            if reason:
                payload["cancel_reason"] = reason
        result = client.request("POST", f"/v1/projects/{_q(pid)}/operations/{_q(op_id)}/cancel", payload)
        op = result.get("operation") if isinstance(result, dict) else None
        if not isinstance(op, dict) or not op.get("operation_id") or not op.get("state"):
            raise InvalidResponse("Invalid operation receipt from cancel endpoint")
        follow_up = command(args, "status", "--project", pid, "--operation", op["operation_id"])
        cooperative = op["state"] == "cancel_requested"
        receipt = {**result, "operation": op, "follow_up_command": follow_up, "cooperative": cooperative}
        if cooperative:
            receipt["note"] = (
                "Cancellation requested cooperatively while the operation is running; "
                f"it may still finish before stopping. Check `{follow_up}`."
            )
        return emit(receipt)
    if not 1 <= args.limit <= 500:
        raise UsageError("--limit must be between 1 and 500")
    query = urlencode({k: v for k, v in vars(args).items() if k in ("state", "kind", "limit") and v is not None})
    result = client.request("GET", f"/v1/projects/{_q(pid)}/operations?{query}")
    if args.text:
        print_operations_text(result["operations"])
        return 0
    return emit(format_operations_list(result, raw=bool(getattr(args, "raw", False))))


def demo(args, remote, emit):
    from .demo import walkthrough
    return walkthrough(args, remote, emit)
