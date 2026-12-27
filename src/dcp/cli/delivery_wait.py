"""Read-only, bounded preflight for scripts that prefer to yield before landing."""
import math
import sys
import time

from .client import InvalidResponse, _q, _with_request_timeout
from .errors import UsageError, emit_error


def register(sub):
    wait = sub.add_parser("wait-ready", help="wait for delivery headroom without submitting or reserving work")
    wait.add_argument("--project")
    wait.add_argument("--task", required=True, action="append", help="task whose delivery must be idle (repeatable)")
    wait.add_argument("--min-free-cpu", type=float, help="minimum available CPU cores (default: any spare CPU)")
    wait.add_argument("--min-free-memory-mb", type=int, help="minimum available MiB (default: any spare memory)")
    wait.add_argument("--timeout", type=float, default=300, help="overall deadline in seconds (default 300)")
    wait.add_argument("--poll-interval", type=float, default=5, help="seconds between checks (default 5)")


def _blockers(get, root, pid, tasks, min_cpu=None, min_memory=None):
    status = get(root + "/status")
    project, counts = status.get("project"), status.get("operations")
    if (not isinstance(project, dict) or project.get("project_id") != pid or not project.get("state")
            or not isinstance(counts, dict) or any(type(counts.get(s)) is not int or counts[s] < 0
                                                   for s in ("queued", "running", "cancel_requested"))):
        raise InvalidResponse("Missing project or operation queue evidence")
    blockers = []
    if project["state"] != "active":
        blockers.append(f"project_{project['state']}")
    if counts["queued"]:
        blockers.append(f"queued_operations={counts['queued']}")

    health = get("/health")
    capacity = health.get("capacity")
    if health.get("status") != "ok" or not isinstance(capacity, dict):
        raise InvalidResponse("A healthy service reporting verification capacity is required")
    for resource, minimum in (("cpu_cores", min_cpu), ("memory_mb", min_memory)):
        used, limit = capacity.get("used_" + resource), capacity.get("max_" + resource)
        if any(type(x) not in (int, float) or not math.isfinite(x) or x < 0 for x in (used, limit)) or limit == 0:
            raise InvalidResponse(f"Missing or invalid verification capacity for {resource}")
        free = limit - used
        if minimum is not None and free < minimum:
            blockers.append(f"free_{resource}={free:g}<{minimum:g}")
        elif free <= 0:
            blockers.append(f"no_free_{resource}")

    # Queued work already blocks every candidate. Inspect only in-flight deliveries,
    # in lifecycle order, so terminal history cannot hide an older operation.
    if blockers or not (counts["running"] or counts["cancel_requested"]):
        return blockers
    for state in ("running", "cancel_requested"):
        rows = get(f"{root}/operations?state={state}&kind=deliver&limit=500").get("operations")
        if not isinstance(rows, list) or len(rows) >= 500:
            raise InvalidResponse(f"Missing or possibly truncated {state} delivery list")
        for row in rows:
            if (not isinstance(row, dict) or row.get("project_id") != pid or row.get("kind") != "deliver"
                    or row.get("state") != state or not isinstance(row.get("payload"), dict)):
                raise InvalidResponse(f"Invalid {state} delivery evidence")
            task = row["payload"].get("task_id")
            if task in tasks:
                return [f"task_delivery_{state}" + (f"={task}" if len(tasks) > 1 else "")]
    return blockers


def wait_ready(args, client, pid, emit):
    tasks = list(dict.fromkeys(task.strip() for task in args.task))
    if "" in tasks:
        raise UsageError("--task must be nonempty")
    for value, flag in ((args.timeout, "--timeout"), (args.poll_interval, "--poll-interval"),
                        (args.min_free_cpu, "--min-free-cpu"), (args.min_free_memory_mb, "--min-free-memory-mb")):
        if value is not None and (value <= 0 or isinstance(value, float) and not math.isfinite(value)):
            raise UsageError(f"{flag} must be positive and finite")
    root = f"/v1/projects/{_q(pid)}"
    deadline = time.monotonic() + args.timeout
    receipt = {"project_id": pid, "task_ids": tasks}
    if len(tasks) == 1:
        receipt["task_id"] = tasks[0]
    last = []

    def get(path):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        response = _with_request_timeout(client, remaining).request("GET", path)
        if not isinstance(response, dict):
            raise InvalidResponse("Missing delivery readiness evidence")
        return response

    try:
        for task in tasks:
            identity = get(f"{root}/tasks/{_q(task)}/spec-rev")
            if identity.get("task_id") != task or identity.get("project_id") != pid:
                raise InvalidResponse(f"Cannot confirm task identity for {task}")
        while time.monotonic() < deadline:
            blockers = _blockers(get, root, pid, tasks, args.min_free_cpu, args.min_free_memory_mb)
            remaining = deadline - time.monotonic()
            if not blockers and remaining > 0:
                return emit({**receipt, "wait_status": "ready", "previous_blockers": last})
            if remaining <= 0:
                break
            if blockers != last and sys.stderr.isatty():
                print("Waiting for delivery readiness — " + ", ".join(blockers), file=sys.stderr)
            last = blockers
            time.sleep(min(args.poll_interval, remaining))
    except TimeoutError:
        pass
    return emit_error("wait_timeout", "Timed out waiting for delivery readiness", retryable=True,
                      details={**receipt, "wait_status": "timeout", "blockers": last or ["deadline_exceeded"]})
