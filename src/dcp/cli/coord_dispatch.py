"""Submit headless turns to Core and serve them from an explicitly configured host."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import asdict
import json
import math
import os
from pathlib import Path
import socket
import sys
import time
import uuid

from ..core.dispatch_queue import DEFAULT_TIMEOUT, MAX_BATCH, TERMINAL_STATES
from ..core.errors import ControlPlaneError, ValidationError
from ..core.harness_policy import PERMISSIONS
from ..harnesses.permissions import DEFAULT_MAX_PERMISSION, resolve_permission
from ..harnesses.registry import resolve_sender_identity
from .client import _q, _resolve_project_id, project_harness_registry
from .errors import emit_error
from .hints import command


def register_dispatch(hosts, add_project_arg):
    send = hosts.add_parser("dispatch", help="queue a headless turn on a registered host harness")
    add_project_arg(send)
    send.add_argument("--to-harness", required=True)
    send.add_argument("--to-model")
    send.add_argument("--to-host")
    send.add_argument("--permission", choices=(*PERMISSIONS, "workspace_write"), default="readonly")
    send.add_argument("--clamp-permission", action="store_true", help="allow downgrade to the host ceiling")
    send.add_argument("--workdir", required=True, help="absolute directory on the worker host")
    source = send.add_mutually_exclusive_group(required=True)
    source.add_argument("--prompt")
    source.add_argument("--prompt-file", type=Path)
    send.add_argument("--from-task")
    send.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="runner timeout in seconds")
    send.add_argument("--id", help="project-scoped idempotency key")
    send.add_argument("--wait", type=float, nargs="?", const=DEFAULT_TIMEOUT, metavar="SECONDS",
                      help="wait for the result (default 600 seconds)")
    status = hosts.add_parser("dispatch-status", help="read a dispatch and its full result")
    add_project_arg(status)
    status.add_argument("--id", required=True)
    worker = hosts.add_parser("dispatch-worker", help="run queued turns within operator-approved directories")
    worker.add_argument("--project", required=True)
    worker.add_argument("--allowed-root", required=True, action="append",
                        help="existing root on this host (repeatable)")
    worker.add_argument("--host-id")
    worker.add_argument("--harness", action="append", help="only claim these harnesses (repeatable)")
    worker.add_argument("--max-concurrent", type=int, default=4)
    poll = worker.add_mutually_exclusive_group()
    poll.add_argument("--once", action="store_true")
    poll.add_argument("--poll-seconds", type=float, default=3)
    worker.add_argument("--max-iterations", type=int)


def _resolve_roots(roots):
    if not roots:
        raise ValidationError("at least one --allowed-root is required")
    resolved = []
    for root in roots:
        if not root:
            raise ValidationError("--allowed-root cannot be empty")
        try:
            path = Path(root).expanduser().resolve(strict=True)
            if not path.is_dir():
                raise ValidationError(f"--allowed-root is not a directory: {root}")
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValidationError(f"invalid --allowed-root: {root}") from exc
        resolved.append(path)
    return resolved


def _workdir(raw, roots):
    try:
        path = Path(raw)
        if not path.is_absolute() or ".." in path.parts:
            return None
        resolved = path.resolve(strict=True)
        if resolved.is_dir() and any(resolved.is_relative_to(root) for root in roots):
            return resolved
    except (OSError, RuntimeError, TypeError, ValueError):
        pass
    return None


def _completion(result, grant):
    error = result.get("error")
    uncertain = (result.get("uncertain") or result.get("timed_out") or result.get("outcome") == "uncertain"
                 or result.get("state") in ("timeout", "uncertain")
                 or str(error).lower().startswith(("timeout", "timed out")))
    ok = result.get("ok") is True and not uncertain
    output = result.get("output") or result.get("raw_output") or result.get("stdout_text") or result.get("payload")
    if output is not None and not isinstance(output, str):
        output = json.dumps(output, ensure_ascii=False)
    return dict(state="uncertain" if uncertain else "succeeded" if ok else "failed", ok=ok,
                effective_permission=grant.effective_permission, exit_code=result.get("exit_code", result.get("returncode")),
                elapsed_s=result.get("elapsed_s"), session_id=result.get("session_id"), output=output, error=error,
                permission_decisions=result.get("permission_decisions", [asdict(grant)]))


class CoordDispatchWorker:
    def __init__(self, client, project, *, allowed_roots, host_id=None, harnesses=None, max_concurrent=4,
                 worker_id=None, registry=None):
        self.allowed_roots = _resolve_roots(allowed_roots)
        if not 1 <= max_concurrent <= MAX_BATCH:
            raise ValidationError(f"--max-concurrent must be between 1 and {MAX_BATCH}")
        self.max_concurrent = max_concurrent
        self.client = client
        self.project = project
        self.host_id = host_id or os.getenv("DCP_HOST_ID") or socket.gethostname()
        self.worker_id = worker_id or uuid.uuid4().hex
        self.registry = registry or project_harness_registry(client, project)
        self.adapters = {}
        names = harnesses if harnesses is not None else self.registry.list_harnesses()
        for name in names:
            adapter = self.registry.resolve(name)
            for key in (adapter.name, *getattr(adapter, "aliases", ())):
                self.adapters[key] = adapter

    def _execute(self, item):
        workdir = _workdir(item["workdir"], self.allowed_roots)
        if workdir is None:
            return dict(state="failed", ok=False, error="workdir_outside_allowed_roots")
        adapter = self.adapters.get(item["target_harness"])
        if adapter is None:
            return dict(state="failed", ok=False, error="harness_not_allowed")
        runner = adapter.headless_run
        try:
            grant = resolve_permission(item["requested_permission"], harness=adapter.name,
                                       ceiling=getattr(runner, "max_permission", DEFAULT_MAX_PERMISSION),
                                       clamp=item["clamp_permission"])
        except ValidationError as exc:
            return dict(state="failed", ok=False, error=f"permission_exceeded: {exc}")
        try:
            # A host may use a custom token_env or expose the same token under other names.
            token = getattr(self.client, "token", None)
            result = runner.run(permission=grant.effective_permission, clamp_permission=item["clamp_permission"],
                                prompt=item["prompt"], workdir=workdir, timeout_sec=item["timeout_sec"],
                                model=item["target_model"], strip_env_prefixes=("DCP_",), disable_dcp_config=True,
                                strip_env_values={token} if token else set())
            return _completion(result, grant)
        except Exception as exc:
            # A plugin can raise after handing off a turn. Do not assume the host did nothing.
            return dict(state="uncertain", ok=False, error=f"runner_exception: {type(exc).__name__}",
                        effective_permission=grant.effective_permission)

    def _process(self, item):
        if item["project_id"] != self.project or item["target_host_id"] not in (None, self.host_id):
            raise ValidationError("dispatch outside worker scope")
        if not item.get("claim_token") or item["lease_until"] <= time.time():
            return dict(dispatch_id=item["dispatch_id"], state="uncertain", error="invalid_or_expired_claim")
        result = self._execute(item)
        path = f"/v1/projects/{_q(self.project)}/dispatches/{_q(item['dispatch_id'])}/complete"
        try:
            settled = self.client.request("POST", path, dict(result, claim_token=item["claim_token"]))["dispatch"]
        except (ControlPlaneError, OSError) as exc:
            # The request could have committed even when the receipt was lost.
            return dict(dispatch_id=item["dispatch_id"], state="uncertain", error=f"settlement: {type(exc).__name__}")
        return {key: settled.get(key) for key in ("dispatch_id", "state", "effective_permission", "error")}

    def _claim(self, limit):
        body = dict(project_ids=[self.project], host_id=self.host_id, harnesses=sorted(self.adapters),
                    worker_id=self.worker_id, limit=limit)
        return self.client.request("POST", "/v1/coordination/dispatches/claim", body)["dispatches"]

    def run_once(self):
        items = self._claim(self.max_concurrent)
        with ThreadPoolExecutor(max_workers=self.max_concurrent) as pool:
            results = list(pool.map(self._process, items))
        return {"claimed": len(items), "results": results}

    def run_loop(self, poll_seconds=3, max_iterations=None):
        if not math.isfinite(poll_seconds) or poll_seconds <= 0:
            raise ValidationError("--poll-seconds must be positive and finite")
        if max_iterations is not None and max_iterations < 1:
            raise ValidationError("--max-iterations must be positive")
        iterations = claimed = 0
        pending = set()
        with ThreadPoolExecutor(max_workers=self.max_concurrent) as pool:
            while max_iterations is None or iterations < max_iterations:
                if len(pending) == self.max_concurrent:
                    wait(pending, return_when=FIRST_COMPLETED)
                for future in list(pending):
                    if future.done():
                        self._report(future.result())
                        pending.remove(future)
                iterations += 1
                try:
                    items = self._claim(self.max_concurrent - len(pending))
                except (ControlPlaneError, OSError) as exc:
                    status = getattr(exc, "http_status", getattr(exc, "code", None))
                    if isinstance(status, int) and 400 <= status < 500 and status not in (409, 429):
                        raise
                    print(json.dumps({"event": "dispatch.worker.error", "error": str(exc)}), file=sys.stderr)
                else:
                    claimed += len(items)
                    pending.update(pool.submit(self._process, item) for item in items)
                if max_iterations is None or iterations < max_iterations:
                    time.sleep(poll_seconds)
            for future in pending:
                self._report(future.result())
        return {"iterations": iterations, "claimed": claimed}

    @staticmethod
    def _report(result):
        if result["state"] == "uncertain":
            print(json.dumps({"event": "dispatch.worker.uncertain", **result}), file=sys.stderr)


def dispatch_command(args, client, *, emit, wait):
    project = _resolve_project_id(args, client)
    path = f"/v1/projects/{_q(project)}/dispatches"
    if args.action == "dispatch-worker":
        worker = CoordDispatchWorker(client, project, allowed_roots=args.allowed_root, host_id=args.host_id,
                                     harnesses=args.harness, max_concurrent=args.max_concurrent)
        emit(worker.run_once() if args.once else worker.run_loop(args.poll_seconds, args.max_iterations))
        return 0
    if args.action == "dispatch-status":
        emit(client.request("GET", f"{path}/{_q(args.id)}?include_output=true"))
        return 0
    if args.wait is not None and (not math.isfinite(args.wait) or args.wait < 0):
        raise ValidationError("--wait must be nonnegative and finite")
    prompt = args.prompt if args.prompt_file is None else args.prompt_file.expanduser().read_text(encoding="utf-8")
    registry = project_harness_registry(client, project)
    harness, thread = resolve_sender_identity(None, os.environ, registry)
    body = dict(target_harness=registry.for_identity(args.to_harness).name, target_model=args.to_model,
                target_host_id=args.to_host, requested_permission=args.permission, clamp_permission=args.clamp_permission,
                workdir=args.workdir, prompt=prompt, from_task_id=args.from_task, from_harness=harness,
                from_thread=thread, timeout_sec=args.timeout, dispatch_id=args.id)
    result = client.request("POST", path, body)
    if args.wait is None:
        emit(result)
        return 0
    did = result["dispatch"]["dispatch_id"]
    receipt = wait(client, f"{path}/{_q(did)}?include_output=true", key="dispatch",
                   matches=lambda item: item["state"] in TERMINAL_STATES, timeout=args.wait, interval=0.25)
    if receipt["wait_status"] == "timeout":
        return emit_error("wait_timeout", "Dispatch still pending. Check its status before retrying.",
                          details=dict(result, wait_status="timeout"), retryable=True,
                          next_action=command(args, "coord", "dispatch-status", "--project", project, "--id", did))
    emit(receipt)
    state = receipt["dispatch"]["state"]
    return 6 if state == "uncertain" else 0 if state == "succeeded" else 1
