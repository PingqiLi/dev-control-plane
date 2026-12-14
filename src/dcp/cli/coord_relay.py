"""Pull coordination deliveries, surface unread references in hooks, and configure local hosts."""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import socket
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from collections.abc import Mapping
from dataclasses import fields, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode

from ..harnesses.protocol import (
    AgentHarness, CAP_OBSERVED_WAKE, MessageWakeRef, WakeAttemptResult,
    format_fixed_wake_prompt, try_format_fixed_wake_prompt,
)
from ..harnesses.builtins import coord_hook_host
from ..harnesses.runtime import observe, observe_permission, runtime_event, runtime_session
from ..harnesses.codex_coord import cache_name, hinted_projects
from ..harnesses.hook_files import _locked_directory, _read_json, _write_json, _inspect_json
from .coord_service import SIDECAR_NAME, setup_antigravity_sidecar
from .workspace_guard import (
    build_hook_command,
    find_workspace_root,
    read_client_origin_and_token,
    read_local_claim_state,
    read_local_dcp_file,
    resolve_primary_repo_root,
)

if TYPE_CHECKING:
    from ..harnesses.registry import HarnessRegistry
    from .client import CliClient

_DELIVERIES = "/v1/coordination/deliveries"
_CACHE_LIMIT = 64
_REF_KEYS = tuple(f.name for f in fields(MessageWakeRef))


def default_harness_registry():
    from ..harnesses.registry import default_harness_registry as registry
    return registry()


def _subagents_active(endpoint, now):
    from ..core.coordination import runtime_is_fresh

    return runtime_is_fresh(endpoint, now) and (
        endpoint.get("runtime_state") == "subagent_active" or endpoint.get("active_subagents", 0) > 0
    )


def _wake_ref(row: Mapping[str, Any]) -> MessageWakeRef:
    data = {key: row[key] for key in _REF_KEYS if key in row}
    data.setdefault("target_task_id", None)
    return MessageWakeRef(**data)


class CoordRelayRunner:
    def __init__(
        self,
        client: CliClient,
        *,
        registry: HarnessRegistry | None = None,
        relay_id: str | None = None,
        host_id: str | None = None, max_workers: int = 4, project_ids=None,
        harness_filter: str | None = None,
        allow_headless_resume: bool = False,
        observe_wait_seconds: float = 10.0,
    ):
        self.client = client
        self.registry = registry
        self.host_id = host_id or os.getenv("DCP_HOST_ID") or socket.gethostname()
        if not 1 <= max_workers <= 64:
            raise ValueError("max_workers must be between 1 and 64")
        self.max_workers = max_workers
        self.project_ids = project_ids
        self.relay_id = relay_id or f"{socket.gethostname()}-{os.getpid()}"
        self.harness_filter = ((registry or default_harness_registry()).for_identity(harness_filter).name
                               if harness_filter else None)
        self.allow_headless_resume = allow_headless_resume
        if not math.isfinite(observe_wait_seconds) or observe_wait_seconds < 0:
            raise ValueError("observe_wait_seconds must be finite and nonnegative")
        self.observe_wait_seconds = observe_wait_seconds

    def _deliver(self, row: Mapping[str, Any]) -> WakeAttemptResult:
        from ..core.errors import ValidationError

        try:
            ref = _wake_ref(row)
            format_fixed_wake_prompt(ref)
        except (TypeError, ValidationError):
            return WakeAttemptResult("failed", "Invalid coordination reference")
        if not ref.target_harness or not ref.target_owner_thread:
            return WakeAttemptResult("failed", "Message has no target session")
        if row.get("expires_at") is not None and row["expires_at"] <= time.time():
            return WakeAttemptResult("suppressed", "Message expired before delivery")
        from .client import project_harness_registry
        registry = self.registry or project_harness_registry(self.client, ref.project_id)
        if self.harness_filter and ref.target_harness != registry.for_identity(self.harness_filter).name:
            return WakeAttemptResult("failed", "Delivery outside claimed harness")
        adapter = registry.for_identity(ref.target_harness).wake
        after = time.time()
        busy = _subagents_active(row.get("endpoint"), after)
        try:
            result = adapter.deliver_wake(
                ref.target_owner_thread, ref,
                allow_headless_resume=self.allow_headless_resume and not row.get("conflict_notice") and not busy,
            )
        except Exception as exc:
            # The adapter may already have handed the prompt to the host.
            return WakeAttemptResult("uncertain", type(exc).__name__, capability=adapter.capability)
        if busy and result.outcome == "suppressed":
            # Core reserves suppressed for a closed mailbox. Only the writer was deferred.
            return WakeAttemptResult("hook_only", "Active subagents; message remains available")
        if result.outcome != "wake_enqueued" or adapter.capability != CAP_OBSERVED_WAKE:
            return result
        deadline = time.monotonic() + self.observe_wait_seconds
        while True:
            try:
                if adapter.observe_turn_started(
                    ref.target_owner_thread, after_ts=after, msg_id=ref.message_id
                ):
                    return replace(result, outcome="turn_started", detail="Observed new turn")
            except Exception:
                return replace(
                    result, outcome="start_unconfirmed", detail="Observation unavailable"
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return replace(
                    result,
                    outcome="start_unconfirmed",
                    detail="No new turn observed within deadline",
                )
            time.sleep(min(remaining, 0.1))

    def _claim(self, limit):
        from .client import project_harness_registry

        body = {"relay_id": self.relay_id, "host_id": self.host_id, "limit": limit,
                "lease_seconds": 60 + self.observe_wait_seconds}
        if self.harness_filter:
            body["harness"] = self.harness_filter
        if self.project_ids is not None:
            body["project_ids"] = self.project_ids
        try:
            sessions = self.client.request("POST", f"{_DELIVERIES}/candidates", body)["sessions"]
            local = []
            registries = {}
            for project, harness, thread in sessions:
                if project not in registries:
                    registries[project] = self.registry or project_harness_registry(self.client, project)
                adapter = registries[project].for_identity(harness)
                if adapter.wake.owns_local_session(thread) or (
                    getattr(adapter.wake, "allow_env_session_fallback", True)
                    and adapter.identity.resolve_session_from_env(os.environ) == thread
                ):
                    local.append([project, harness, thread])
            return self.client.request("POST", f"{_DELIVERIES}/claim", {**body, "local_sessions": local})
        except Exception as exc:
            if getattr(exc, "http_status", getattr(exc, "code", None)) in (401, 403):
                raise
            return {"claimed": 0, "outcome": "uncertain", "detail": f"claim: {type(exc).__name__}"}

    def run_once(self) -> dict[str, Any]:
        claim = self._claim(self.max_workers)
        if "outcome" in claim:
            return claim
        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            results = list(pool.map(self._settle_one, claim["deliveries"]))
        summary = {"claimed": len(results), "results": results}
        unsettled = [r["message_id"] for r in results if r["outcome"] in ("uncertain", "failed")]
        if unsettled:
            summary.update(outcome="uncertain", unsettled_message_ids=unsettled)
        return summary

    def _settle_one(self, row):
        payload = {
            "project_id": row["project_id"],
            "message_id": row["message_id"],
            "claim_token": row["delivery_claim_token"],
        }
        if not payload["claim_token"]:
            return {"project_id": row["project_id"], "message_id": row["message_id"],
                    "outcome": "uncertain", "detail": "Delivery claim has no fencing token"}
        try:
            result = self._deliver(row)
        except Exception as exc:
            result = WakeAttemptResult("uncertain", type(exc).__name__)
        payload.update(
            outcome=result.outcome, detail=result.detail[:512], external_ref=result.external_ref
        )
        outcome = result.outcome
        detail = result.detail[:512]
        try:
            reply = self.client.request("POST", f"{_DELIVERIES}/settle", payload)
            # Core rechecks the owner generation before accepting settlement.
            settled = reply.get("delivery") or reply.get("message") or reply
            outcome = settled.get("delivery_state", outcome)
        except Exception as exc:
            # The server fences this lease and expires lost settlements to uncertain.
            # Do not replay either the command or the settlement request.
            outcome, detail = "uncertain", f"settle: {type(exc).__name__}"
        return {
            "project_id": row["project_id"],
            "message_id": row["message_id"],
            "outcome": outcome,
            "detail": detail,
        }

    def run_loop(self, poll_seconds: float = 3.0, max_iterations: int | None = None) -> dict:
        if not math.isfinite(poll_seconds) or poll_seconds < 0:
            raise ValueError("poll_seconds must be finite and nonnegative")
        summary = {"claimed": 0, "iterations": 0}
        unsettled = set()

        def record(result, iteration):
            if result.get("outcome") not in ("failed", "uncertain"):
                return
            if max_iterations is None:
                print(json.dumps({"event": "coord.relay.error", "iteration": iteration, **result}), file=sys.stderr)
            else:
                summary["outcome"] = "uncertain"
                summary.setdefault("results", []).append(result)
                if "message_id" in result:
                    unsettled.add(result["message_id"])

        # Poll for new work while previous recipients are still observing their turns.
        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            pending = {}
            while max_iterations is None or summary["iterations"] < max_iterations:
                if len(pending) == self.max_workers:
                    wait(pending, return_when=FIRST_COMPLETED)
                for future in list(pending):
                    if future.done():
                        record(future.result(), pending.pop(future))
                summary["iterations"] += 1
                iteration = summary["iterations"]
                batch = self._claim(self.max_workers - len(pending))
                record(batch, iteration)
                for row in batch.get("deliveries", ()):
                    pending[pool.submit(self._settle_one, row)] = iteration
                    summary["claimed"] += 1
                if max_iterations is None or iteration < max_iterations:
                    time.sleep(poll_seconds)
            for future, iteration in pending.items():
                record(future.result(), iteration)
        if unsettled:
            summary["unsettled_message_ids"] = sorted(unsettled)
        return summary


def _watch_client(args: argparse.Namespace) -> CliClient:
    if args.db:
        from ..core.db import StateDB
        from ..server import ControlPlaneApp
        from .client import _LocalAppClient

        return _LocalAppClient(ControlPlaneApp(StateDB(args.db.expanduser())))
    origin, token = read_client_origin_and_token(
        config_path=args.config,
        core_url=args.core_url,
        token_env=args.token_env,
    )
    if not origin:
        raise ValueError("No client configuration")
    # Keep the server, pipeline and executor stack off the host hook path.
    from urllib.request import Request, urlopen

    class WatchClient:
        def request(self, method, path, payload=None):
            headers = {"Accept": "application/json"}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            data = None
            if payload is not None:
                headers["Content-Type"] = "application/json"
                data = json.dumps(payload).encode()
            request = Request(origin.rstrip("/") + path, data=data, headers=headers, method=method)
            with urlopen(request, timeout=args.timeout) as response:
                return json.load(response)

    return WatchClient()


def _watch_project(args, payload):
    if project := args.project or os.getenv("DCP_PROJECT"):
        return project
    workspaces = payload.get("workspacePaths") or []
    cwd = payload.get("cwd") or (workspaces[0] if workspaces else Path.cwd())
    root = find_workspace_root(Path(cwd), set())
    if root is None:
        return None
    for path in dict.fromkeys((root, resolve_primary_repo_root(root)[0])):
        config = read_local_dcp_file(path)
        project = config.get("project_id") or config.get("project")
        if isinstance(project, dict):
            project = project.get("id") or project.get("project_id")
        if isinstance(project, str) and project.strip():
            return project.strip()
    # Linked worktrees may be bound to a task without a checked-in project file.
    return (read_local_claim_state(root) or {}).get("project_id")


def _fetch_inbox(args: argparse.Namespace, payload: Mapping[str, Any], host: str, thread: str):
    project = _watch_project(args, payload)
    if project:
        return _project_inbox(args, project, host, thread)


def _publish_runtime(args, payload, host, thread, state):
    try:
        project = _watch_project(args, payload)
        if project:
            _watch_client(args).request("POST", "/v1/coordination/endpoints/register", {
                "project_id": project, "host_id": os.getenv("DCP_HOST_ID") or socket.gethostname(),
                "harness": host, "session_id": thread, **state,
            })
    except Exception:
        # Missing write scope or an offline endpoint must not prevent an inbox read.
        pass


def _project_inbox(args, project, host, thread):
    query = urlencode(
        {
            "harness": host,
            "owner_thread": thread,
            "include_read": "false",
            "limit": 500,
        }
    )
    client = _watch_client(args)
    response = client.request("GET", f"/v1/projects/{quote(project, safe='')}/messages?{query}")
    return project, response["messages"]


def _next_notice(
    adapter: AgentHarness,
    event: str,
    payload: Mapping[str, Any],
    thread: str,
    project: str,
    messages: list[dict[str, Any]],
    *,
    limit: int = 1,
) -> dict[str, Any]:
    name = cache_name(project, adapter.name, thread)
    path = Path.home() / ".local/state/dcp/coord-watch"
    phase = "stop" if event == "Stop" else "pre"
    # seq is the Core's immutable insertion order. Separate high-water marks
    # preserve at-most-once delivery even after an unread ID ages out of the LRU.
    with _locked_directory(path, cache=True) as directory:
        state = _read_json(directory, name, cache=True)
        seen = state.get("seen", {})
        through = state.get(phase, 0)
        notices = []
        for row in sorted(messages, key=lambda m: m.get("seq", 0)):
            if (
                row.get("project_id"),
                row.get("target_harness"),
                row.get("target_owner_thread"),
            ) != (project, adapter.name, thread) or row.get("state", "pending") not in (
                "pending",
                "delivered",
            ):
                continue
            seq = row.get("seq", 0)
            mid = row.get("message_id")
            if type(seq) is not int or seq <= through or phase in seen.get(mid, []):
                continue
            try:
                notice = try_format_fixed_wake_prompt(_wake_ref(row))
            except TypeError:
                continue
            if not notice:
                continue
            notices.append(notice)
            flags = seen.pop(mid, [])
            seen[mid] = [*flags, phase]
            through = seq
            if len(notices) >= limit:
                break
        if not notices:
            return {}
        output = adapter.hooks.format_hook_output(event, "\n\n".join(notices), payload=payload)
        if output:
            state["seen"] = dict(list(seen.items())[-_CACHE_LIMIT:])
            state[phase] = through
            _write_json(directory, name, state)
        return output


def run_coord_watch_cli(argv: list[str], *, stdin_text: str | None = None) -> int:
    """Fail open on invalid hooks, unavailable mailboxes, or a busy local cache."""
    try:
        from .watch_options import parse_watch
        args = parse_watch("coord-watch", argv)
        raw = (
            stdin_text
            if stdin_text is not None
            else ("" if sys.stdin.isatty() else sys.stdin.read())
        )
        payload = json.loads(raw)
        adapter = coord_hook_host(args.host, payload)
        host = adapter.name
        event = runtime_event(payload)
        observing = event in getattr(adapter.hooks, "runtime_events", ())
        thread = (runtime_session(adapter, event, payload) if observing
                  else adapter.identity.resolve_session_from_hook(payload))
        output = {}
        state = None
        if thread and observing:
            try:
                state = observe(host, thread, event, payload)
            except (OSError, ValueError):
                pass
        if thread:
            try:
                observe_permission(host, thread, payload)
            except (OSError, ValueError):
                pass
        mail = (thread and event in getattr(adapter.hooks, "mail_events", adapter.hooks.coord_events)
                and adapter.hooks.format_hook_output(event, "DCP coordination notice", payload=payload))
        if state or mail:
            # DNS, SQLite locks and stalled reads must not hold up a host hook.
            # Only the calling thread can modify the watermark or emit output.
            inbox = []

            def fetch() -> None:
                try:
                    result = _fetch_inbox(args, payload, host, thread)
                    if result:
                        inbox.append(result)
                except Exception:
                    result = None
                if host != "codex" or args.project or os.getenv("DCP_PROJECT"):
                    return
                for project in hinted_projects(thread):
                    if result and project == result[0]:
                        continue
                    try:
                        inbox.append(_project_inbox(args, project, host, thread))
                    except Exception:
                        # An inaccessible project must not hide another inbox.
                        continue

            deadline = time.monotonic() + min(2.0, max(0.001, args.timeout))
            workers = [threading.Thread(target=fetch, daemon=True)] if mail else []
            if state:
                workers.append(threading.Thread(target=_publish_runtime, daemon=True,
                                                args=(args, payload, host, thread, state)))
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(max(0, deadline - time.monotonic()))
            # An extra hinted project must not starve a completed primary lookup.
            # A Stop hook may be the only opportunity to report a burst of mail.
            for project, messages in tuple(inbox):
                if messages:
                    limit = 8 if host == "codex" and event == "Stop" else 1
                    output = _next_notice(adapter, event, payload, thread, project, messages, limit=limit)
                    if output:
                        break
    except SystemExit as exc:
        if exc.code == 0:
            return 0
        output = {}
    except Exception:
        output = {}
    print(json.dumps(output, ensure_ascii=False))
    return 0


def install_coord_hooks(*, hosts=None, dcp_bin=None,
                        agy_hooks_path=None, codex_hooks_path=None, claude_hooks_path=None, remove=False):
    registry = default_harness_registry()
    overrides = {"antigravity": agy_hooks_path, "codex": codex_hooks_path, "claude-code": claude_hooks_path}
    result = {}
    for host in (registry.hook_harnesses() if hosts is None else [registry.resolve(name) for name in hosts]):
        path = overrides.get(host.name) or host.hooks.path
        cmd = build_hook_command(host.name, dcp_bin=dcp_bin, action="coord-watch")
        result[host.name] = host.hooks.configure(path, {"coord-watch": cmd}, remove=remove)
    return result


def _claude_coord_requested(adapter: AgentHarness, report: dict, scope: str | None) -> bool:
    """Installing Claude alone does not opt in. A disabled or partial hook still does."""
    names = (adapter.name, *getattr(adapter, "aliases", ()))
    return bool(
        adapter.identity.resolve_session_from_env(os.environ)
        or os.getenv("CLAUDECODE") == "1"
        or os.getenv("DCP_HARNESS", "").strip().casefold() in names
        or scope in names
        or any(report[event].get("index") is not None for event in adapter.hooks.coord_events)
    )


def diagnose_local_coord(
    *,
    registry: HarnessRegistry | None = None,
    agy_config_path: Path | None = None,
    agy_hooks_path: Path | None = None,
    claude_hooks_path: Path | None = None,
    codex_hooks_path: Path | None = None,
    codex_toml_path: Path | None = None,
) -> dict[str, Any]:
    registry = registry or default_harness_registry()
    adapters = {name: registry.resolve(name).wake.diagnose() for name in registry.list_harnesses()}
    warnings = []
    if os.getenv("CODEX_THREAD_ID") and os.getenv("ANTIGRAVITY_CONVERSATION_ID"):
        warnings.append("Both session variables are present. Specify --harness.")
    config = agy_config_path or Path.home() / ".gemini/config/config.json"
    manifest = config.parent / "sidecars" / SIDECAR_NAME / "sidecar.json"
    sidecar = {"path": str(manifest), "installed": False, "enabled": False}
    try:
        definition = _inspect_json(manifest)
        command = definition.get("command")
        args = definition.get("args", [])
        if args[:2] == ["-m", "dcp"]:
            args = args[2:]
        while args[:1] in (["--db"], ["--config"], ["--core-url"], ["--token-env"]):
            args = args[2:]
        sidecar["installed"] = bool(command and args[:2] == ["coord", "relay"])
        scope: str | None = None
        if sidecar["installed"]:
            scope = "all"
            for idx, token in enumerate(args[2:], start=2):
                if token == "--harness" and idx + 1 < len(args):
                    scope = str(args[idx + 1])
                    break
                if token.startswith("--harness="):
                    scope = token.split("=", 1)[1]
                    break
            sidecar["scope"] = scope
        sidecar["executable"] = bool(command and shutil.which(command))
        sidecar["enabled"] = (
            _inspect_json(config).get("sidecars", {}).get(SIDECAR_NAME, {}).get("enabled") is True
        )
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        sidecar["error"] = str(exc)
    if not (sidecar["installed"] and sidecar["enabled"]):
        warnings.append("Antigravity coordination sidecar missing or disabled")
    else:
        if not sidecar["executable"]:
            warnings.append("Antigravity coordination sidecar command is unavailable")
        if sidecar.get("scope") not in ("all", None):
            warnings.append(
                f"Coordination sidecar only relays '{sidecar['scope']}'; "
                "re-run `dcp coord setup-sidecar` to unify all harnesses"
            )
    hooks = {}
    overrides = {"antigravity": agy_hooks_path, "codex": codex_hooks_path, "claude-code": claude_hooks_path}
    for adapter in registry.hook_harnesses():
        name, host = adapter.name, adapter.hooks
        path = overrides.get(name) or host.path
        try:
            report = host.inspect(path, ("coord-watch",), codex_config=codex_toml_path)
            hooks[name] = report
            if name == "claude-code" and claude_hooks_path is None and not _claude_coord_requested(
                adapter, report, sidecar.get("scope")
            ):
                report["status"] = "inactive"
            else:
                for event in getattr(host, "mail_events", host.coord_events):
                    if not report[event]["installed"]:
                        warnings.append(f"{name} {event} coordination hook missing or disabled")
                    elif report[event].get("requires_interactive_trust"):
                        warnings.append(f"{name} {event} coordination hook needs interactive trust")
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            hooks[name] = {"path": str(path), "error": str(exc)}
            warnings.append(f"Invalid {name} hook configuration")
        if "hooks" in adapters[name]:
            adapters[name]["hooks"] = hooks[name]
    for name, info in adapters.items():
        if hooks.get(name, {}).get("status") == "inactive":
            continue
        if "binary" in info and not info["binary"]:
            warnings.append(f"{name} executable missing")
        if name != "codex" and info.get("version_split"):
            warnings.append(f"{name} executables have different versions")
        warnings.extend(f"Broken link: {path}" for path in info.get("broken_links", []))
    queue = adapters.get("codex", {}).get("queue_check")
    if queue and queue["status"] == "unsupported":
        missing = ", ".join(queue["missing_flags"])
        warnings.append(f"Selected codex queue lacks {missing}. Update Codex or set DCP_CODEX_BIN.")
    elif queue and queue["status"] == "unverified":
        warnings.append(
            f"Cannot verify selected codex queue --help ({queue['reason']}). Check DCP_CODEX_BIN."
        )
    return {
        "adapters": adapters,
        "sidecar": sidecar,
        "hooks": hooks,
        "warnings": warnings,
        "ok": not warnings,
    }
