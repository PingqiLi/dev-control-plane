"""CLI commands for task messages, resource leases and local coordination hosts."""

from __future__ import annotations

import argparse
import csv
import math
import os
import shlex
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.parse import urlencode

from ..core.coordination import DEFAULT_TTL_SECONDS, MAX_MESSAGE_BODY_BYTES
from ..core.errors import ValidationError
from .errors import emit_error
from .hints import command
from .client import CliClient, project_harness_registry, _q, _resolve_project_id, _with_request_timeout
from .coord_dispatch import dispatch_command, register_dispatch
from .coord_relay import (
    CoordRelayRunner, diagnose_local_coord, install_coord_hooks,
)
from ..harnesses.registry import resolve_sender_identity, resolve_target_harness


def _add_body_options(parser: argparse.ArgumentParser, *, reply: bool) -> None:
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--body", help="message text, or - to read from stdin")
    source.add_argument("--body-file", type=Path, help="read UTF-8 message text from this file")
    kinds = ("reply", "commitment", "reject") if reply else ("note", "request", "review_request", "commitment", "reject")
    parser.add_argument("--kind", choices=kinds, default=kinds[0])
    parser.add_argument("--claim-token", help="active claim token for --from-task")
    parser.add_argument("--strict-sender", action="store_true", help="require the active sender claim or its session")
    parser.add_argument("--from-model", help="sender model (defaults to the local environment or task author model)")
    parser.add_argument("--to-model", help="address a headless recipient using this model")
    parser.add_argument("--to-host", help="route the wake to this relay host ID")
    parser.add_argument("--from-task", help="sender task ID (return address for replies)")
    parser.add_argument("--harness", help="select the sending harness when multiple sessions are present")
    parser.add_argument("--ttl", type=int, default=DEFAULT_TTL_SECONDS, help="message lifetime in seconds")
    parser.add_argument("--reply-id" if reply else "--id", dest="message_id", help="idempotent message ID")
    window = parser.add_argument_group("commitment window (--kind commitment)")
    window.add_argument("--scope", help="what the sender commits to")
    window.add_argument("--not-before", help="start of the window (ISO timestamp)")
    window.add_argument("--not-after", help="end of the window (ISO timestamp)")
    window.add_argument("--timezone", help="timezone for timestamps without an offset (default UTC)")
    window.add_argument("--verify-cmd", help="command the recipient can use to verify the commitment")


def register_wait(sub, add_project_arg, *, task=False):
    parser = sub.add_parser("wait", help="wait for a task state or a message reply")
    add_project_arg(parser)
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument("--poll-interval", type=float, default=0.5)
    if task:
        parser.add_argument("--id", required=True, dest="task_id")
        parser.add_argument("--states", default="done,ready,cancelled")
    else:
        parser.add_argument("--kind", help="only match replies of this kind")
        parser.add_argument("--reply-to", required=True)


def _wait(client, path, *, key, matches, timeout, interval):
    if not math.isfinite(timeout) or timeout < 0 or not math.isfinite(interval) or interval <= 0:
        raise ValidationError("timeout must be nonnegative and poll-interval must be positive and finite")
    deadline = time.monotonic() + timeout
    while True:
        remaining = max(0.001, deadline - time.monotonic())
        try:
            probe = client if timeout == 0 else _with_request_timeout(client, remaining)
            item = probe.request("GET", path)[key]
            if item is not None and matches(item):
                return {"wait_status": "matched", key: item}
        except TimeoutError:
            pass
        except URLError as exc:
            if not isinstance(exc.reason, TimeoutError):
                raise
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"wait_status": "timeout", key: None}
        time.sleep(min(interval, remaining))


def wait_for_task(args, client, project):
    from ..core.tasks import TASK_STATE_SET
    states = {s.strip() for s in args.states.split(",")}
    if not states <= TASK_STATE_SET:
        raise ValidationError("unknown task state")
    return _wait(client, f"/v1/projects/{_q(project)}/tasks/{_q(args.task_id)}", key="task",
                 matches=lambda task: task["state"] in states, timeout=args.timeout, interval=args.poll_interval)


def register_coord_subcommands(
    sub: argparse._SubParsersAction, *, add_project_arg: Callable[[argparse.ArgumentParser], None],
) -> None:
    msg = sub.add_parser("msg", help="send and read cross-task or direct-session coordination messages")
    messages = msg.add_subparsers(dest="action", required=True)
    register_wait(messages, add_project_arg)
    release = messages.add_parser("request-release", help="ask a holder to release paths and subscribe to the release")
    add_project_arg(release)
    release.add_argument("--to-task", required=True)
    release.add_argument("--paths", required=True)
    release.add_argument("--from-task")
    release.add_argument("--harness")
    send = messages.add_parser("send", help="send a message to a task's current owner or directly to a session thread")
    target = send.add_mutually_exclusive_group(required=True)
    target.add_argument("--to-task", help="target task ID (suppressed automatically if task completes or changes owner)")
    target.add_argument("--to-thread", help="target session/thread ID (direct harness session delivery)")
    send.add_argument("--to-harness", help="target harness for --to-thread (e.g. antigravity, codex, claude-code; auto-detected if omitted)")
    send.add_argument("--subject")
    send.add_argument("--wait", type=float, default=0, help="seconds to wait for a reply (0–60, default 0)")
    _add_body_options(send, reply=False)
    inbox = messages.add_parser("inbox", help="list message references and commands to read them")
    inbox.add_argument("--task")
    inbox.add_argument("--harness")
    inbox.add_argument("--thread")
    inbox.add_argument("--include-read", action="store_true")
    inbox.add_argument("--limit", type=int, default=50)
    read = messages.add_parser("read", help="read a message by ID")
    read.add_argument("--ack", action="store_true", help="also acknowledge the message")
    reply = messages.add_parser("reply", help="reply to the original sender's task or session")
    reply.add_argument("--no-ack", action="store_true", help="do not automatically acknowledge the original message")
    _add_body_options(reply, reply=True)
    ack = messages.add_parser("ack", help="acknowledge a message")
    check = messages.add_parser("check-window", help="check a commitment before using its time window")
    check.add_argument("--min-minutes", type=float, required=True)
    reconcile = messages.add_parser("reconcile", help="record the verified outcome of one uncertain wake")
    reconcile.add_argument("--outcome", choices=("delivered", "failed", "retry"), required=True)
    reconcile.add_argument("--detail", required=True)
    add_project_arg(reconcile)
    for parser in (read, reply, ack, check, reconcile):
        parser.add_argument("--id", required=True, help="existing message ID")
    for parser in (send, inbox, read, reply, ack):
        parser.add_argument("--raw", action="store_true", help="emit full unmodified server JSON payload")
    for parser in (send, inbox, read, reply, ack, check):
        add_project_arg(parser)

    res = sub.add_parser("res", help="inspect shared resources and coordinate their leases")
    resources = res.add_subparsers(dest="action", required=True)
    listing = resources.add_parser("list", help="list configured resources and current holders")
    acquire = resources.add_parser("acquire", help="acquire a lease for a claimed task")
    acquire.add_argument("--mode", choices=("shared", "exclusive"), help="defaults to the registered resource mode")
    acquire.add_argument("--reason")
    renew = resources.add_parser("renew", help="extend an active lease")
    renew.add_argument("--grant-token", required=True, help="grant token returned by acquire")
    release = resources.add_parser("release", help="release a task's lease")
    authorization = release.add_mutually_exclusive_group(required=True)
    authorization.add_argument("--grant-token", help="grant token returned by acquire")
    authorization.add_argument("--force", action="store_true", help="release as a project administrator")
    verify = resources.add_parser("verify-fence", help="verify the epoch before using a fenced resource")
    verify.add_argument("--epoch", required=True, type=int)
    for parser in (acquire, renew):
        parser.add_argument("--ttl", type=int, help="lease lifetime in seconds (defaults to the resource setting)")
    for parser in (acquire, renew, release, verify):
        parser.add_argument("--resource", required=True, help="registered resource key")
        parser.add_argument("--task", required=parser is not verify, help="holder task ID")
    for parser in (listing, acquire, renew, release, verify):
        add_project_arg(parser)

    coord = sub.add_parser("coord", help="manage local harness wake delivery")
    hosts = coord.add_subparsers(dest="action", required=True)
    register_dispatch(hosts, add_project_arg)
    relay = hosts.add_parser("relay", help="claim, deliver and settle pending wake notices")
    relay.add_argument("--harness", help="only deliver notices for this harness")
    polling = relay.add_mutually_exclusive_group()
    polling.add_argument("--once", action="store_true")
    polling.add_argument("--poll-seconds", type=float, default=3.0)
    relay.add_argument("--max-iterations", type=int)
    relay.add_argument("--relay-id")
    relay.add_argument("--host-id", help="local relay host (defaults to DCP_HOST_ID or the hostname)")
    relay.add_argument("--max-workers", type=int, default=4)
    relay.add_argument("--project", action="append", dest="project_ids")
    relay.add_argument("--observe-wait", type=float, default=10.0, help="seconds to observe a new turn")
    relay.add_argument("--allow-headless-resume", action="store_true")
    consume = hosts.add_parser("consume", help="answer matching messages using a read-only headless harness")
    add_project_arg(consume)
    consume.add_argument("--harness", required=True)
    consume.add_argument("--model")
    consume.add_argument("--host-id")
    consume.add_argument("--kinds", default="request,review_request")
    consume.add_argument("--max-hops", type=int, default=3)
    polling = consume.add_mutually_exclusive_group()
    polling.add_argument("--once", action="store_true")
    polling.add_argument("--poll-seconds", type=float, default=5)
    service = hosts.add_parser("install-service", help="install or remove a supervised user relay")
    service.add_argument("--backend", choices=("auto", "launchd", "systemd", "antigravity-sidecar"), default="auto")
    service.add_argument("--uninstall", action="store_true")
    service.add_argument("--host-id")
    service.add_argument("--harness")
    service.add_argument("--poll-seconds", type=float, default=3)
    service.add_argument("--allow-headless-resume", action="store_true")
    service.add_argument("--dry-run", action="store_true")
    hosts.add_parser("doctor", help="diagnose harness identity, binaries, hooks and sidecar")
    sidecar = hosts.add_parser("setup-sidecar", help="install the unified local relay sidecar")
    sidecar.add_argument("--poll-seconds", type=float, default=3.0)
    sidecar.add_argument("--harness", help="optional harness filter (omit to relay all local harnesses)")
    sidecar.add_argument("--no-enable", action="store_true")
    hooks = hosts.add_parser("install-hooks", help="install coordination hooks for one or more local hosts")
    remove_hooks = hosts.add_parser("uninstall-hooks", help="remove managed coordination hooks")
    for parser in (hooks, remove_hooks):
        parser.add_argument("--host", action="extend", nargs="+")


def _provided(**fields: Any) -> dict[str, Any]:
    return {key: value for key, value in fields.items() if value is not None}


def _message_body(args: argparse.Namespace) -> str:
    try:
        if args.body_file is not None:
            with args.body_file.expanduser().open(encoding="utf-8") as source:
                return source.read(MAX_MESSAGE_BODY_BYTES + 1)
        return sys.stdin.read(MAX_MESSAGE_BODY_BYTES + 1) if args.body == "-" else args.body
    except (OSError, UnicodeError) as exc:
        raise ValidationError(f"Cannot read message text: {exc}. Supply UTF-8 via --body or --body-file.") from exc


def _message_payload(args: argparse.Namespace, registry) -> dict[str, Any]:
    harness, thread = resolve_sender_identity(args.harness, os.environ, registry)
    window = _provided(scope=args.scope, not_before=args.not_before, not_after=args.not_after,
                       timezone=args.timezone, verify_cmd=args.verify_cmd)
    if args.kind == "commitment":
        missing = [
            "--" + key.replace("_", "-")
            for key in ("scope", "not_before", "not_after") if key not in window
        ]
        if missing:
            raise ValidationError(f"Pass {' '.join(missing)} with --kind commitment")
    elif window:
        raise ValidationError("Pass --kind commitment to specify a commitment window")
    return _provided(body=_message_body(args), kind=args.kind, from_task_id=args.from_task,
                     from_harness=harness, from_thread=thread, message_id=args.message_id,
                     claim_token=args.claim_token, strict_sender=args.strict_sender,
                     from_model=args.from_model or os.getenv("DCP_MODEL") or os.getenv("DCP_AUTHOR_MODEL"),
                     target_model=args.to_model, target_host_id=args.to_host,
                     ttl_seconds=args.ttl, commitment=window or None)


def _wait_for_reply(
    client: CliClient, path: str, message: dict[str, Any], seconds: float, *, raw: bool = False,
) -> dict[str, Any]:
    result = _wait(client, f"{path}/{_q(message['message_id'])}/reply", key="reply", matches=bool,
                   timeout=seconds, interval=0.5)
    reply = result["reply"]
    if not raw:
        message = _compact_view(message, "sent")
        if isinstance(reply, dict):
            reply = _compact_view(reply, "read")
    return dict(message=message, reply=reply, wait_status="replied" if reply else "pending")


_COMPACT_READ_REQUIRED = ("message_id", "project_id", "target_task_id", "kind", "state", "body")
_COMPACT_READ_OPTIONAL = ("subject", "from_task_id", "from_harness", "in_reply_to", "commitment", "reply_cmd", "metadata")
_COMPACT_INBOX_REQUIRED = ("message_id", "project_id", "target_task_id", "kind", "state", "read_cmd")
_COMPACT_INBOX_OPTIONAL = ("subject", "from_task_id", "from_harness", "in_reply_to")
_COMPACT_ACK_REQUIRED = ("message_id", "project_id", "target_task_id", "state")
_COMPACT_SENT_REQUIRED = ("message_id", "project_id", "target_task_id", "kind", "state")
_COMPACT_SENT_OPTIONAL = (
    "subject", "from_task_id", "from_harness", "from_thread", "in_reply_to",
    "commitment", "reply_cmd", "read_cmd", "sender_attested",
)

_COMPACT_SESSION_READ_REQUIRED = (
    "message_id", "project_id", "target_owner_thread", "target_harness", "kind", "state", "body",
)
_COMPACT_SESSION_READ_OPTIONAL = (
    "subject", "from_task_id", "from_harness", "from_thread", "in_reply_to", "commitment", "reply_cmd",
)
_COMPACT_SESSION_INBOX_REQUIRED = (
    "message_id", "project_id", "target_owner_thread", "target_harness", "kind", "state", "read_cmd",
)
_COMPACT_SESSION_INBOX_OPTIONAL = (
    "subject", "from_task_id", "from_harness", "from_thread", "in_reply_to",
)
_COMPACT_SESSION_ACK_REQUIRED = (
    "message_id", "project_id", "target_owner_thread", "target_harness", "state",
)
_COMPACT_SESSION_SENT_REQUIRED = (
    "message_id", "project_id", "target_owner_thread", "target_harness", "kind", "state",
)


def _compact_message(
    message: dict[str, Any],
    required: tuple[str, ...],
    optional: tuple[str, ...] = (),
) -> dict[str, Any]:
    compact = {key: message[key] for key in required if key in message}
    for key in (*optional, "from_model", "target_model", "target_host_id"):
        value = message.get(key)
        if value is not None and value != "":
            compact[key] = value
    return compact


def _compact_view(message: dict[str, Any], view: str) -> dict[str, Any]:
    is_session = message.get("target_task_id") is None
    if view == "read":
        return _compact_message(
            message,
            _COMPACT_SESSION_READ_REQUIRED if is_session else _COMPACT_READ_REQUIRED,
            _COMPACT_SESSION_READ_OPTIONAL if is_session else _COMPACT_READ_OPTIONAL,
        )
    if view == "inbox":
        return _compact_message(
            message,
            _COMPACT_SESSION_INBOX_REQUIRED if is_session else _COMPACT_INBOX_REQUIRED,
            _COMPACT_SESSION_INBOX_OPTIONAL if is_session else _COMPACT_INBOX_OPTIONAL,
        )
    if view == "sent":
        compact = _compact_message(
            message,
            _COMPACT_SESSION_SENT_REQUIRED if is_session else _COMPACT_SENT_REQUIRED,
            _COMPACT_SENT_OPTIONAL,
        )
        if message.get("idempotent_replay"):
            compact["idempotent_replay"] = True
        return compact
    return _compact_message(
        message,
        _COMPACT_SESSION_ACK_REQUIRED if is_session else _COMPACT_ACK_REQUIRED,
    )


def _messages(args: argparse.Namespace, client: CliClient, path: str, registry) -> dict[str, Any]:
    if args.action == "wait":
        suffix = "?" + urlencode({"kind": args.kind}) if args.kind else ""
        return _wait(client, f"{path}/{_q(args.reply_to)}/reply{suffix}", key="reply", matches=bool,
                     timeout=args.timeout, interval=args.poll_interval)
    if args.action == "request-release":
        harness, owner = resolve_sender_identity(args.harness, os.environ, registry)
        return client.request("POST", path + "/request-release",
                              _provided(target_task_id=args.to_task, requested_paths=next(csv.reader([args.paths])),
                                        from_task_id=args.from_task, from_thread=owner, from_harness=harness))
    raw = bool(getattr(args, "raw", False))
    if args.action == "inbox":
        harness = registry.for_identity(args.harness).name if args.harness else None
        query = urlencode(_provided(task_id=args.task, harness=harness, owner_thread=args.thread,
                                    include_read=str(args.include_read).lower(), limit=args.limit))
        result = client.request("GET", f"{path}?{query}")
        if not raw and isinstance(result.get("messages"), list):
            result["messages"] = [
                _compact_view(item, "inbox") if isinstance(item, dict) else item
                for item in result["messages"]
            ]
        return result
    if args.action == "send":
        if not 0 <= args.wait <= 60:
            raise ValidationError("Pass --wait between 0 and 60 seconds (0 returns immediately)")
        if args.to_task and args.to_harness:
            raise ValidationError("Pass --to-harness only with --to-thread")
        payload = _message_payload(args, registry)
        if args.wait:
            can_reply = bool(args.from_task) or (
                bool(payload.get("from_thread")) and bool(payload.get("from_harness"))
            )
            if not can_reply:
                raise ValidationError(
                    "Pass --from-task or send from a recognized session so the recipient can reply"
                )
        if args.to_task:
            payload.update(_provided(target_task_id=args.to_task, subject=args.subject))
        else:
            target_harness = resolve_target_harness(args.to_thread, args.to_harness, registry)
            payload.update(_provided(
                target_thread=args.to_thread, target_harness=target_harness, subject=args.subject,
            ))
        result = client.request("POST", path, payload)
        if args.wait:
            return _wait_for_reply(client, path, result["message"], args.wait, raw=raw)
    else:
        path += "/" + _q(args.id)
        if args.action == "reply":
            payload = _message_payload(args, registry)
            ack_original = not bool(getattr(args, "no_ack", False))
            if ack_original:
                payload["ack_original"] = True
            result = client.request("POST", path + "/reply", payload)
            if ack_original:
                if "original_acked" in result:
                    result.pop("original_acked")
                else:
                    try:
                        client.request("POST", path + "/ack")
                    except Exception:
                        pass
        elif args.action == "ack":
            result = client.request("POST", path + "/ack")
            if not raw and isinstance(result.get("message"), dict):
                result["message"] = _compact_view(result["message"], "ack")
            return result
        elif args.action == "reconcile":
            return client.request("POST", path + "/reconcile", {"outcome": args.outcome, "detail": args.detail})
        elif args.action == "check-window":
            return client.request("POST", path + "/check-window", {"min_minutes": args.min_minutes})
        else:
            result = client.request("GET", path + ("?mark_read=true" if args.ack else ""))
    message = result["message"]
    if args.action != "read":
        result["next_action"] = command(args, *shlex.split(message["read_cmd"])[1:])
    elif (message.get("metadata") or {}).get("kind") == "merge_conflict":
        action = "context" if message["metadata"]["status"] == "recheck" else "show"
        result["next_action"] = command(args, "task", action, "--project", message["project_id"],
                                        "--id", message["target_task_id"])
        if message["state"] in ("pending", "delivered"):
            result["ack_command"] = command(args, "msg", "ack", "--project", message["project_id"],
                                             "--id", message["message_id"])
    elif (message.get("metadata") or {}).get("kind") == "dependency_ready":
        result["next_action"] = command(args, "task", "context", "--project", message["project_id"],
                                        "--id", message["target_task_id"])
    elif message.get("reply_cmd"):
        result["next_action"] = command(args, *shlex.split(message["reply_cmd"])[1:])
    elif message["state"] in ("pending", "delivered"):
        result["next_action"] = command(args, "msg", "ack", "--project", message["project_id"],
                                        "--id", message["message_id"])
    if args.action == "read" and not raw:
        result["message"] = _compact_view(message, "read")
    elif args.action in ("send", "reply") and not raw:
        result["message"] = _compact_view(message, "sent")
    return result


def _resources(args: argparse.Namespace, client: CliClient, path: str, project: str) -> dict[str, Any]:
    if args.action == "list":
        return client.request("GET", path)
    payload = _provided(task_id=args.task)
    if args.action in ("acquire", "renew"):
        payload.update(_provided(ttl_seconds=args.ttl))
    if args.action == "acquire":
        payload.update(_provided(mode=args.mode, reason=args.reason))
    elif args.action == "release" and args.force:
        payload["force"] = True
    elif args.action in ("renew", "release"):
        payload["grant_token"] = args.grant_token
    elif args.action == "verify-fence":
        payload["epoch"] = args.epoch
    result = client.request("POST", f"{path}/{_q(args.resource)}/{args.action}", payload)
    lease = result.get("lease")
    if lease and lease["guarantee"] == "fenced":
        result["next_action"] = command(args, "res", "verify-fence", "--project", project,
                                        "--resource", args.resource, "--task", args.task,
                                        "--epoch", lease["fence_epoch"])

    return result


def local_coord_command(args: argparse.Namespace) -> dict[str, Any]:
    try:
        if args.action == "doctor":
            return diagnose_local_coord()
        if args.action in ("setup-sidecar", "install-service"):
            from .coord_service import install_service

            client_args = []
            for flag in ("db", "config", "core_url", "token_env"):
                value = getattr(args, flag, None)
                if value:
                    client_args.extend(("--" + flag.replace("_", "-"), str(value.expanduser().resolve() if isinstance(value, Path) else value)))
            if args.action == "setup-sidecar":
                return install_service(backend="antigravity-sidecar", poll_seconds=args.poll_seconds,
                                       enable=not args.no_enable, harness=args.harness, client_args=client_args)
            return install_service(backend=args.backend, host_id=args.host_id, harness=args.harness,
                                   poll_seconds=args.poll_seconds, allow_headless_resume=args.allow_headless_resume,
                                   uninstall=args.uninstall, dry_run=args.dry_run, client_args=client_args)
        if args.action in ("install-hooks", "uninstall-hooks"):
            return install_coord_hooks(hosts=tuple(dict.fromkeys(args.host)) if args.host else None,
                                       remove=args.action == "uninstall-hooks")
        raise ValidationError(f"unsupported local coordination action: {args.action}")
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc


def _coord_relay(args: argparse.Namespace, client: CliClient) -> dict[str, Any]:
    try:
        if args.max_iterations is not None and args.max_iterations < 1:
            raise ValidationError("Pass a positive --max-iterations")
        if not math.isfinite(args.observe_wait) or args.observe_wait < 0:
            raise ValidationError("Pass a finite, nonnegative --observe-wait")
        runner = CoordRelayRunner(
            client, harness_filter=args.harness, relay_id=args.relay_id,
            host_id=args.host_id, max_workers=args.max_workers, project_ids=args.project_ids,
            observe_wait_seconds=args.observe_wait, allow_headless_resume=args.allow_headless_resume,
        )
        if args.once:
            return runner.run_once()
        return runner.run_loop(poll_seconds=args.poll_seconds, max_iterations=args.max_iterations)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc


def dispatch_coord_command(args: argparse.Namespace, client: CliClient, *, emit: Callable[[Any], None]) -> int:
    if args.command == "coord" and args.action in ("dispatch", "dispatch-status", "dispatch-worker"):
        return dispatch_command(args, client, emit=emit, wait=_wait)
    if args.command == "coord" and args.action == "consume":
        from .coord_consumer import HeadlessMessageConsumer

        consumer = HeadlessMessageConsumer(client, _resolve_project_id(args, client), args.harness,
                                           model=args.model, kinds=[s.strip() for s in args.kinds.split(",")],
                                           max_hops=args.max_hops, host_id=args.host_id)
        result = consumer.run_once() if args.once else consumer.run_loop(args.poll_seconds)
    elif args.command == "coord":
        result = _coord_relay(args, client)
    else:
        project = _resolve_project_id(args, client)
        base = f"/v1/projects/{_q(project)}"
        if args.command == "msg":
            needs_registry = args.action in ("send", "reply", "request-release") or (
                args.action == "inbox" and args.harness)
            registry = project_harness_registry(client, project) if needs_registry else None
            result = _messages(args, client, base + "/messages", registry)
        else:
            result = _resources(args, client, base + "/resources", project)
    if result.get("wait_status") == "timeout":
        return emit_error("wait_timeout", "No reply yet. Confirm task state and coordinate before resuming.",
                          retryable=True, details=result,
                          next_action=command(args, "msg", "read", "--project", project, "--id", args.reply_to))
    if args.action == "check-window" and not result["ok"]:
        return emit_error("window_unavailable", result["reason"], details=result)
    if args.action == "verify-fence" and not result["valid"]:
        return emit_error("invalid_fence", result["reason"], details=result)
    if result.get("outcome") == "uncertain" or any(
        isinstance(item, dict) and item.get("outcome") == "uncertain" for item in result.get("results", [])
    ):
        return emit_error("uncertain", "Verify the relay delivery with the recipient before retrying", details=result)
    emit(result)
    return 0
