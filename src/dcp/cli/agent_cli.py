"""Unified subagent invocation & Run lifecycle CLI (`dcp agent`)."""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as wait_futures
from dataclasses import asdict
import json
import math
import os
from pathlib import Path
import signal
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

from ..core.errors import ValidationError
from ..core.harness_policy import EFFORTS, PERMISSIONS
from ..core.reviewer_defaults import DEFAULT_REVIEWER_PROFILES
from ..harnesses import HarnessRegistry
from ..harnesses.caller import (
    BUILTIN_MODEL_PATTERNS,
    DEFAULT_MAX_CALL_DEPTH,
    detect_caller_context,
    resolve_agent_permission,
    resolve_agent_target,
)
from ..harnesses.health import version_of
from ..harnesses.presets import PRESETS
from ..harnesses.protocol import Harness
from ..harnesses.run_worker import execute_run_dir
from ..harnesses.runs import (
    DEFAULT_MAX_RESPONSE_CHARS,
    ISOLATION_MODES,
    RUN_STATES,
    TERMINAL_RUN_STATES,
    apply_context_hygiene,
    artifact_paths,
    cancel_run,
    cleanup_isolation,
    create_run_record,
    finalize_run,
    gc_runs,
    inspect_run,
    list_runs,
    new_run_id,
    prepare_isolation,
    read_meta,
    reconcile_run,
    run_dir_for,
    spawn_background_worker,
    steer_run,
    update_meta,
    wait_for_runs,
)
from ..harnesses.stream_monitor import resolve_agent_timeouts
from .errors import emit_error


def register(sub) -> None:
    agent = sub.add_parser("agent", help="orchestrate local subagents with permission inheritance & isolation (recommended)")
    actions = agent.add_subparsers(dest="action", required=True)

    call = actions.add_parser("call", help="run one subagent turn (sync or --bg) with inherited caller permissions")
    call.add_argument("--target", help="agent alias, profile name, or <harness>:<model>[@<effort>]")
    call.add_argument("--harness", help="explicit registered harness name or alias")
    call.add_argument("--model", help="target model name (auto-infers harness when --harness is omitted)")
    call.add_argument("--effort", choices=EFFORTS, help="reasoning effort override")
    call.add_argument(
        "--permission",
        choices=("inherit", *PERMISSIONS, "workspace_write"),
        default="inherit",
        help="permission tier (default: inherit caller permission)",
    )
    call.add_argument("--clamp-permission", action="store_true", help="allow downgrade to caller or explicit ceiling")
    call.add_argument("--sandbox", action="store_true", help="enforce OS terminal sandbox even at workspace_full")
    call.add_argument(
        "--allow-fallback",
        action="store_true",
        help="allow trying configured agent fallback targets on launch/availability failure",
    )
    call.add_argument("--workdir", type=Path, default=Path("."), help="working directory (default: current)")
    call.add_argument(
        "--isolation",
        choices=ISOLATION_MODES,
        default="none",
        help="workspace isolation mode: none, scratch (isolated temp dir), or worktree (Git worktree)",
    )
    call.add_argument("--bg", "--background", dest="background", action="store_true",
                      help="run detached in background and return a run_id handle immediately")
    call.add_argument("--resume", metavar="RUN_ID",
                      help="resume a prior dcp agent run by run_id (inherits harness, model, workdir and session)")
    call.add_argument("--session", help="existing raw subagent session or conversation ID to resume")
    call.add_argument(
        "--timeout",
        type=float,
        metavar="SEC",
        help="wall-clock safety cap in seconds (positive; default scales with effort)",
    )
    call.add_argument(
        "--no-wall-timeout",
        action="store_true",
        help="disable wall-clock safety cap and rely on --idle-timeout liveness + manual cancel",
    )
    call.add_argument(
        "--idle-timeout",
        type=float,
        metavar="SEC",
        help="liveness/inactivity timeout in seconds without new stream events (0 disables; default scales with effort)",
    )
    call.add_argument(
        "--ephemeral",
        action="store_true",
        help="opt out of session persistence (disables --resume on the resulting run)",
    )
    call.add_argument(
        "--transport",
        choices=("auto", "protocol", "cli"),
        help="transport mode: auto (native protocol when available, CLI fallback), protocol (require native), or cli",
    )
    call.add_argument("--max-tool-calls", type=int, metavar="N", help="semantic budget cap on tool calls before graceful interrupt")
    call.add_argument("--max-tokens", type=int, metavar="N", help="semantic budget cap on total tokens before graceful interrupt")
    call.add_argument("--max-turns", type=int, metavar="N", help="turn budget cap (forwarded to harnesses supporting --max-turns)")
    call.add_argument("--max-budget-usd", type=float, metavar="USD", help="dollar budget cap (forwarded to harnesses supporting --max-budget-usd)")
    call.add_argument("--json-schema", type=Path, metavar="PATH", help="JSON schema file for structured output")
    call.add_argument("--dry-run", action="store_true", help="resolve caller, target, permission and argv without launching")
    call.add_argument(
        "--max-response-chars",
        type=int,
        default=DEFAULT_MAX_RESPONSE_CHARS,
        metavar="N",
        help=f"truncate stdout response above N chars while saving full text to response_file (0 disables; default {DEFAULT_MAX_RESPONSE_CHARS})",
    )
    call.add_argument(
        "--max-depth",
        type=int,
        default=DEFAULT_MAX_CALL_DEPTH,
        help=f"maximum nested agent call depth (default: {DEFAULT_MAX_CALL_DEPTH})",
    )
    source = call.add_mutually_exclusive_group(required=True)
    source.add_argument("--prompt")
    source.add_argument("--prompt-file", type=Path, metavar="PATH")

    wait_p = actions.add_parser("wait", help="wait for one or more background runs to complete")
    wait_p.add_argument("run_ids", nargs="+", metavar="RUN_ID")
    wait_p.add_argument("--any", dest="any_one", action="store_true", help="return as soon as any specified run finishes")
    wait_p.add_argument("--timeout", type=float, metavar="SEC", help="maximum seconds to wait (exit 5 on timeout)")
    wait_p.add_argument("--max-response-chars", type=int, default=DEFAULT_MAX_RESPONSE_CHARS, metavar="N")

    runs_p = actions.add_parser("runs", help="list active and recent local agent runs with reconciled state")
    runs_p.add_argument("--state", choices=RUN_STATES, help="filter runs by state")
    runs_p.add_argument("--limit", type=int, default=20, help="maximum runs to return (default: 20)")

    inspect_p = actions.add_parser("inspect", help="inspect bounded liveness, progress and recent events for one run")
    inspect_p.add_argument("run_id", metavar="RUN_ID")
    inspect_p.add_argument("--tail", type=int, default=10, help="recent event summaries to return (default: 10)")
    inspect_p.add_argument("--include-partial", action="store_true", help="include bounded partial/final response preview")
    inspect_p.add_argument("--max-response-chars", type=int, default=DEFAULT_MAX_RESPONSE_CHARS, metavar="N")

    steer_p = actions.add_parser("steer", help="send a live mid-turn steering/wrap-up prompt to a running protocol-backed run")
    steer_p.add_argument("run_id", metavar="RUN_ID")
    steer_src = steer_p.add_mutually_exclusive_group(required=True)
    steer_src.add_argument("--prompt")
    steer_src.add_argument("--prompt-file", type=Path, metavar="PATH")

    cancel_p = actions.add_parser("cancel", help="terminate one or more running background runs by process group")
    cancel_p.add_argument("run_ids", nargs="*", metavar="RUN_ID")
    cancel_p.add_argument("--all", dest="cancel_all", action="store_true", help="cancel all currently running runs")
    cancel_p.add_argument("--grace", type=float, default=2.5, metavar="SEC", help="SIGTERM grace seconds before SIGKILL")

    gc_p = actions.add_parser("gc", help="clean up finished run directories, scratch dirs and clean worktrees")
    gc_p.add_argument("--older-than", type=float, default=24.0, metavar="HOURS",
                      help="only clean runs finished more than N hours ago (default: 24)")
    gc_p.add_argument("--all", dest="remove_all", action="store_true", help="consider all finished runs regardless of age")
    gc_p.add_argument("--force", action="store_true", help="also remove worktrees with uncommitted or unmerged changes")
    gc_p.add_argument("--dry-run", action="store_true", help="preview removals without deleting anything")

    batch_p = actions.add_parser("batch", help="execute multiple independent agent runs with bounded concurrency")
    batch_p.add_argument("--spec", required=True, help="JSON array or NDJSON spec file path, or '-' for stdin")
    batch_p.add_argument("--max-concurrent", type=int, default=4, help="maximum concurrent runs (default: 4)")
    batch_p.add_argument("--fail-fast", action="store_true", help="cancel remaining active runs after first failure")
    batch_p.add_argument("--max-response-chars", type=int, default=DEFAULT_MAX_RESPONSE_CHARS, metavar="N")

    ls = actions.add_parser("list", help="list available harnesses, model patterns, aliases and caller context")
    ls.add_argument("--no-probe", action="store_true", help="skip executable auth probes for faster output")

    actions.add_parser("whoami", help="inspect the current calling session and its resolved permission tier")


def _child_env(caller, grant) -> dict[str, str]:
    extra = {
        "DCP_CALL_DEPTH": str(caller.depth + 1),
        "DCP_CALLER_PERMISSION": grant.effective_permission,
    }
    if caller.harness:
        extra["DCP_PARENT_HARNESS"] = caller.harness
    if caller.session_id:
        extra["DCP_PARENT_SESSION"] = caller.session_id
    return extra


def _permission_doc(grant) -> dict[str, Any]:
    return {
        "requested": grant.requested_permission,
        "caller": grant.caller_permission,
        "caller_source": grant.caller_source,
        "caller_harness": grant.caller_harness,
        "caller_session_id": grant.caller_session_id,
        "ceiling": grant.ceiling,
        "ceiling_source": grant.ceiling_source,
        "effective": grant.effective_permission,
        "clamped": grant.clamped,
    }


def _load_resume_context(resume_run_id: str, args) -> dict[str, Any]:
    rdir = run_dir_for(resume_run_id)
    meta, receipt = reconcile_run(rdir)
    if meta.get("state") == "running":
        raise ValidationError(f"run {resume_run_id} is still running; wait or cancel before resuming")
    session_id = meta.get("session_id") or (receipt or {}).get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValidationError(f"run {resume_run_id} has no recorded session_id to resume")
    prior_workdir = Path(str(meta.get("workdir") or ""))
    if not prior_workdir.is_dir():
        raise ValidationError(f"workdir for run {resume_run_id} no longer exists: {prior_workdir}")
    if args.isolation != "none":
        raise ValidationError("--resume cannot be combined with --isolation; it reuses the prior run's workdir")
    if args.harness and args.harness.strip():
        prior_harness = str(meta.get("harness") or "")
        if prior_harness and args.harness.strip().casefold() not in (prior_harness.casefold(),):
            # Allow registered alias matching prior_harness via caller resolution later; check canonical there.
            pass
    return {
        "parent_run_id": meta["run_id"],
        "harness": meta.get("harness"),
        "model": meta.get("model"),
        "effort": meta.get("effort") or "",
        "session_id": session_id.strip(),
        "workdir": prior_workdir,
        "isolation": meta.get("isolation", "none"),
        "original_workdir": meta.get("original_workdir") or str(prior_workdir),
        "repo_root": meta.get("repo_root"),
        "worktree_branch": meta.get("worktree_branch"),
        "base_sha": meta.get("base_sha"),
        "sandbox": bool(meta.get("sandbox")),
    }


def _prepare_call_plan(args, registry, caller):
    if args.resume and args.session:
        raise ValidationError("choose either --resume <run_id> or --session <session_id>, not both")
    if args.background and args.dry_run:
        raise ValidationError("--bg cannot be combined with --dry-run")
    if args.max_response_chars is None or isinstance(args.max_response_chars, bool) or not isinstance(args.max_response_chars, int) or args.max_response_chars < 0:
        raise ValidationError("--max-response-chars must be a non-negative integer")
    if args.max_depth is None or isinstance(args.max_depth, bool) or not isinstance(args.max_depth, int) or args.max_depth < 1:
        raise ValidationError("--max-depth must be a positive integer")
    prompt = args.prompt if args.prompt_file is None else args.prompt_file.expanduser().read_text(encoding="utf-8")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValidationError("prompt must not be empty")
    if args.timeout is not None and (
        isinstance(args.timeout, bool)
        or not isinstance(args.timeout, (int, float))
        or not math.isfinite(args.timeout)
        or args.timeout <= 0
    ):
        raise ValidationError("--timeout must be a positive finite number")
    no_wall_timeout = bool(getattr(args, "no_wall_timeout", False))
    idle_timeout_arg = getattr(args, "idle_timeout", None)
    if idle_timeout_arg is not None and (
        isinstance(idle_timeout_arg, bool)
        or not isinstance(idle_timeout_arg, (int, float))
        or not math.isfinite(idle_timeout_arg)
        or idle_timeout_arg < 0
    ):
        raise ValidationError("--idle-timeout must be a non-negative finite number")
    ephemeral = bool(getattr(args, "ephemeral", False))
    if ephemeral and (args.resume or args.session):
        raise ValidationError("--ephemeral cannot be combined with --resume or --session")
    schema = None
    if args.json_schema is not None:
        if isinstance(args.json_schema, dict):
            schema = args.json_schema
        else:
            schema = json.loads(Path(args.json_schema).expanduser().read_text(encoding="utf-8"))
            if not isinstance(schema, dict):
                raise ValidationError("--json-schema must contain a JSON object")

    resumed = _load_resume_context(args.resume, args) if args.resume else None
    if resumed is not None:
        if args.harness:
            requested_host = registry.resolve(args.harness).name
            if requested_host != resumed["harness"]:
                raise ValidationError(
                    f"--harness {args.harness!r} conflicts with resumed run {resumed['parent_run_id']} ({resumed['harness']})"
                )
        if args.target and str(args.target).strip():
            probe_target = resolve_agent_target(
                registry,
                target=args.target,
                model=args.model,
                effort=args.effort or resumed["effort"] or None,
            )
            if probe_target.harness != resumed["harness"]:
                raise ValidationError(
                    f"--target {args.target!r} ({probe_target.harness}) conflicts with resumed run "
                    f"{resumed['parent_run_id']} ({resumed['harness']})"
                )
            if probe_target.source == "harness_target" and not args.model and resumed["model"]:
                target = resolve_agent_target(
                    registry,
                    target=args.target,
                    harness=resumed["harness"],
                    model=resumed["model"],
                    effort=args.effort or resumed["effort"] or None,
                )
            else:
                target = probe_target
        else:
            target = resolve_agent_target(
                registry,
                harness=resumed["harness"],
                model=args.model or resumed["model"],
                effort=args.effort or resumed["effort"] or None,
            )
        base_workdir = resumed["workdir"]
        resume_session_id = resumed["session_id"]
        sandbox = bool(args.sandbox or resumed["sandbox"])
    else:
        base_workdir = Path(args.workdir).expanduser().resolve()
        if not base_workdir.is_dir():
            raise ValidationError(f"--workdir must be a directory: {base_workdir}")
        target = resolve_agent_target(
            registry,
            target=args.target,
            harness=args.harness,
            model=args.model,
            effort=args.effort,
        )
        resume_session_id = args.session or ""
        sandbox = bool(args.sandbox)

    max_depth = args.max_depth
    if caller.depth > 0:
        max_depth = min(max_depth, DEFAULT_MAX_CALL_DEPTH)
    grant = resolve_agent_permission(
        args.permission,
        caller=caller,
        explicit_ceiling=target.explicit_ceiling,
        clamp=args.clamp_permission,
        harness=target.harness,
        max_depth=max_depth,
    )
    try:
        timeout_sec, idle_timeout_sec = resolve_agent_timeouts(
            effort=target.effort,
            explicit_timeout=args.timeout,
            explicit_idle_timeout=idle_timeout_arg,
            no_wall_timeout=no_wall_timeout,
            configured_timeout=target.timeout_sec,
            configured_idle_timeout=target.idle_timeout_sec,
        )
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    transport = getattr(args, "transport", None) or target.transport or "auto"
    if transport not in ("auto", "protocol", "cli"):
        raise ValidationError(f"invalid --transport: {transport!r}")
    max_tool_calls = getattr(args, "max_tool_calls", None)
    if max_tool_calls is None:
        max_tool_calls = target.max_tool_calls
    max_tokens = getattr(args, "max_tokens", None)
    if max_tokens is None:
        max_tokens = target.max_tokens
    max_turns = getattr(args, "max_turns", None)
    if max_turns is None:
        max_turns = target.max_turns
    max_budget_usd = getattr(args, "max_budget_usd", None)
    if max_budget_usd is None:
        max_budget_usd = target.max_budget_usd
    for label, val in (("--max-tool-calls", max_tool_calls), ("--max-tokens", max_tokens), ("--max-turns", max_turns)):
        if val is not None and (isinstance(val, bool) or not isinstance(val, int) or val <= 0):
            raise ValidationError(f"{label} must be a positive integer")
    if max_budget_usd is not None and (
        isinstance(max_budget_usd, bool)
        or not isinstance(max_budget_usd, (int, float))
        or not math.isfinite(max_budget_usd)
        or max_budget_usd <= 0
    ):
        raise ValidationError("--max-budget-usd must be a positive finite number")
    if timeout_sec is None:
        host = registry.resolve(target.harness)
        supports_fn = getattr(host.headless_run, "supports_streaming", None)
        supported = False
        if callable(supports_fn):
            try:
                supported = bool(supports_fn(grant.effective_permission, stream_events=True, transport=transport))
            except TypeError:
                supported = bool(supports_fn(grant.effective_permission, stream_events=True))
        if not supported:
            raise ValidationError(
                f"{target.harness} ({grant.effective_permission}, transport={transport}) does not support live streaming heartbeats yet; "
                "pass an explicit --timeout <SEC> instead of --no-wall-timeout"
            )
    return {
        "prompt": prompt,
        "schema": schema,
        "target": target,
        "grant": grant,
        "base_workdir": base_workdir,
        "resumed": resumed,
        "resume_session_id": resume_session_id,
        "sandbox": sandbox,
        "ephemeral": ephemeral,
        "transport": transport,
        "timeout_sec": timeout_sec,
        "idle_timeout_sec": idle_timeout_sec,
        "max_tool_calls": max_tool_calls,
        "max_tokens": max_tokens,
        "max_turns": max_turns,
        "max_budget_usd": float(max_budget_usd) if max_budget_usd is not None else None,
        "extra_env": _child_env(caller, grant),
    }


def _create_prepared_run(plan: dict[str, Any], args, caller) -> tuple[str, Path, dict[str, Any]]:
    rid = new_run_id()
    rdir = run_dir_for(rid)
    resumed = plan["resumed"]
    if resumed is not None:
        iso_info = {
            "isolation": resumed["isolation"],
            "workdir": str(resumed["workdir"]),
            "original_workdir": resumed["original_workdir"],
            "owns_workdir": False,
            "repo_root": resumed["repo_root"],
            "worktree_branch": resumed["worktree_branch"],
            "base_sha": resumed["base_sha"],
        }
    else:
        iso_info = prepare_isolation(rid, rdir, isolation=args.isolation, base_workdir=plan["base_workdir"])

    target = plan["target"]
    grant = plan["grant"]
    meta = {
        "run_id": rid,
        "harness": target.harness,
        "model": target.model,
        "effort": target.effort,
        "target_source": target.source,
        "profile": target.profile_name,
        "sandbox": plan["sandbox"],
        "ephemeral": plan["ephemeral"],
        "requested_transport": plan["transport"],
        "timeout_sec": plan["timeout_sec"],
        "idle_timeout_sec": plan["idle_timeout_sec"],
        "depth": caller.depth + 1,
        "permission": _permission_doc(grant),
        "parent_run_id": resumed["parent_run_id"] if resumed else None,
        **iso_info,
    }
    request_spec = {
        "prompt": plan["prompt"],
        "json_schema": plan["schema"],
        "timeout_sec": 0 if plan["timeout_sec"] is None else plan["timeout_sec"],
        "idle_timeout_sec": plan["idle_timeout_sec"],
        "ephemeral": plan["ephemeral"],
        "transport": plan["transport"],
        "max_tool_calls": plan["max_tool_calls"],
        "max_tokens": plan["max_tokens"],
        "max_turns": plan["max_turns"],
        "max_budget_usd": plan["max_budget_usd"],
        "allow_fallback": bool(args.allow_fallback),
        "fallbacks": list(target.fallbacks),
        "clamp_permission": bool(args.clamp_permission),
        "resume_session_id": plan["resume_session_id"],
        "extra_env": plan["extra_env"],
    }
    try:
        return create_run_record(meta=meta, request_spec=request_spec)
    except BaseException:
        cleanup_isolation(rdir, iso_info)
        raise


def _execute_sync_run(rdir: Path, *, cancel_event: threading.Event | None = None) -> dict[str, Any]:
    update_meta(rdir, {"pid": os.getpid(), "started_at": time.time()})
    local_cancel = cancel_event if cancel_event is not None else threading.Event()
    install_sig = cancel_event is None and threading.current_thread() is threading.main_thread()
    prev_term = None
    if install_sig:
        def _on_term(_signum, _frame):
            local_cancel.set()

        prev_term = signal.signal(signal.SIGTERM, _on_term)
    try:
        return execute_run_dir(rdir, cancel_event=local_cancel)
    except BaseException as exc:
        meta = read_meta(rdir) or {}
        if meta.get("state") not in TERMINAL_RUN_STATES:
            is_cancel = isinstance(exc, KeyboardInterrupt) or local_cancel.is_set()
            finalize_run(
                rdir,
                {
                    "ok": False,
                    "state": "cancelled" if is_cancel else "failed",
                    "cancelled": is_cancel,
                    "harness": meta.get("harness"),
                    "model": meta.get("model"),
                    "effort": meta.get("effort", ""),
                    "target_source": meta.get("target_source"),
                    "profile": meta.get("profile"),
                    "workdir": meta.get("workdir"),
                    "sandbox": bool(meta.get("sandbox")),
                    "depth": meta.get("depth", 1),
                    "permission": meta.get("permission"),
                    "session_id": meta.get("session_id"),
                    "response": "",
                    "structured_output": None,
                    "denied_actions": [],
                    "usage": None,
                    "elapsed_s": round(max(0.0, time.time() - float(meta.get("started_at") or time.time())), 2),
                    "exit_code": None,
                    "uncertain": False,
                    "error_code": "cancelled" if is_cancel else "sync_run_exception",
                    "error": "interrupted" if isinstance(exc, KeyboardInterrupt) else f"{type(exc).__name__}: {exc}"[:300],
                },
            )
        raise
    finally:
        if install_sig and prev_term is not None:
            signal.signal(signal.SIGTERM, prev_term)


def _run_call(args, registry, emit) -> int:
    caller = detect_caller_context(os.environ, registry=registry)
    plan = _prepare_call_plan(args, registry, caller)
    target = plan["target"]
    grant = plan["grant"]

    if args.dry_run:
        host = registry.resolve(target.harness)
        raw = host.headless_run.run(
            permission=grant.effective_permission,
            clamp_permission=args.clamp_permission,
            prompt=plan["prompt"],
            workdir=plan["base_workdir"],
            model=target.model or None,
            effort=target.effort,
            session_id=plan["resume_session_id"],
            force_sandbox=plan["sandbox"],
            timeout_sec=0 if plan["timeout_sec"] is None else plan["timeout_sec"],
            idle_timeout_sec=plan["idle_timeout_sec"],
            json_schema=plan["schema"],
            ceiling_override=grant.ceiling,
            disable_dcp_config=True,
            extra_env=plan["extra_env"],
            persist_session=not plan["ephemeral"],
            stream_events=True,
            transport=plan["transport"],
            max_tool_calls=plan["max_tool_calls"],
            max_tokens=plan["max_tokens"],
            max_turns=plan["max_turns"],
            max_budget_usd=plan["max_budget_usd"],
            dry_run=True,
        )
        preview = {
            "ok": bool(raw.get("ok")),
            "dry_run": True,
            "harness": target.harness,
            "model": target.model,
            "effort": target.effort,
            "target_source": target.source,
            "profile": target.profile_name,
            "isolation": plan["resumed"]["isolation"] if plan["resumed"] else args.isolation,
            "workdir": str(plan["base_workdir"]),
            "sandbox": plan["sandbox"],
            "ephemeral": plan["ephemeral"],
            "transport": raw.get("transport") or plan["transport"],
            "capabilities": raw.get("capabilities"),
            "timeout_sec": plan["timeout_sec"],
            "idle_timeout_sec": plan["idle_timeout_sec"],
            "depth": caller.depth + 1,
            "permission": _permission_doc(grant),
            "session_id": plan["resume_session_id"] or None,
            "argv": raw.get("argv", []),
            "env_keys": raw.get("env_keys", []),
            "stdin_present": bool(raw.get("stdin_present")),
            "error": raw.get("error"),
        }
        if plan["resumed"]:
            preview["parent_run_id"] = plan["resumed"]["parent_run_id"]
        if not preview["ok"]:
            return emit_error("agent_call_failed", preview.get("error") or "dry-run failed", details=preview)
        return emit(preview)

    rid, rdir, meta = _create_prepared_run(plan, args, caller)
    if args.background:
        try:
            pid, pgid = spawn_background_worker(rdir)
        except BaseException:
            cleanup_isolation(rdir, meta)
            raise
        return emit(
            {
                "ok": True,
                "run_id": rid,
                "state": "running",
                "pid": pid,
                "pgid": pgid,
                "harness": meta["harness"],
                "model": meta["model"],
                "effort": meta["effort"],
                "target_source": meta["target_source"],
                "profile": meta["profile"],
                "isolation": meta["isolation"],
                "workdir": meta["workdir"],
                "sandbox": meta["sandbox"],
                "ephemeral": meta.get("ephemeral", False),
                "timeout_sec": meta.get("timeout_sec"),
                "idle_timeout_sec": meta.get("idle_timeout_sec"),
                "depth": meta["depth"],
                "permission": meta["permission"],
                "parent_run_id": meta.get("parent_run_id"),
                "artifacts": artifact_paths(rdir),
            }
        )

    receipt = _execute_sync_run(rdir)
    bounded = apply_context_hygiene(receipt, max_response_chars=args.max_response_chars)
    if not bounded["ok"]:
        code = "uncertain" if bounded.get("uncertain") else (bounded.get("error_code") or "agent_call_failed")
        return emit_error(code, bounded.get("error") or "agent call failed", details=bounded)
    return emit(bounded)


def _run_wait(args, emit) -> int:
    if args.timeout is not None and (not math.isfinite(args.timeout) or args.timeout < 0):
        raise ValidationError("--timeout must be non-negative and finite")
    if args.max_response_chars < 0:
        raise ValidationError("--max-response-chars must be non-negative")
    res = wait_for_runs(
        args.run_ids,
        any_one=args.any_one,
        timeout_sec=args.timeout,
        max_response_chars=args.max_response_chars,
    )
    if res["timed_out"]:
        return emit_error(
            "wait_timeout",
            "Timed out waiting for agent runs; runs remain active.",
            details=res,
            retryable=True,
        )
    emit(res)
    if res["uncertain"]:
        return 6
    return 0 if res["ok"] else 1


def _run_cancel(args, emit) -> int:
    if not args.run_ids and not args.cancel_all:
        raise ValidationError("specify at least one RUN_ID or pass --all")
    targets = list(args.run_ids)
    if args.cancel_all:
        targets = [entry["run_id"] for entry in list_runs(state="running", limit=1000)]
    results = [cancel_run(rid, grace_sec=args.grace) for rid in dict.fromkeys(targets)]
    return emit({"cancelled": results, "count": len(results)})


def _parse_batch_specs(spec_arg: str) -> list[dict[str, Any]]:
    raw = sys.stdin.read() if spec_arg == "-" else Path(spec_arg).expanduser().read_text(encoding="utf-8")
    text = raw.strip()
    if not text:
        raise ValidationError("batch spec is empty")
    items: list[Any]
    if text.startswith("["):
        parsed = json.loads(text)
        if not isinstance(parsed, list):
            raise ValidationError("batch spec JSON must be an array")
        items = parsed
    else:
        items = [json.loads(line) for line in text.splitlines() if line.strip()]
    if not items:
        raise ValidationError("batch spec contains no tasks")
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValidationError(f"batch item {idx} must be a JSON object")
    return items


def _batch_item_args(item: dict[str, Any], default_max_chars: int) -> SimpleNamespace:
    prompt = item.get("prompt")
    prompt_file = Path(item["prompt_file"]) if item.get("prompt_file") else None
    if (prompt is None) == (prompt_file is None):
        raise ValidationError("each batch item must provide exactly one of 'prompt' or 'prompt_file'")
    isolation = str(item.get("isolation") or "none")
    if isolation not in ISOLATION_MODES:
        raise ValidationError(f"invalid batch item isolation: {isolation!r}")
    raw_max_chars = item.get("max_response_chars", default_max_chars)
    if raw_max_chars is None or isinstance(raw_max_chars, bool) or not isinstance(raw_max_chars, int):
        raise ValidationError("batch item 'max_response_chars' must be an integer")
    raw_max_depth = item.get("max_depth", DEFAULT_MAX_CALL_DEPTH)
    if raw_max_depth is None or isinstance(raw_max_depth, bool) or not isinstance(raw_max_depth, int):
        raise ValidationError("batch item 'max_depth' must be an integer")
    return SimpleNamespace(
        target=item.get("target"),
        harness=item.get("harness"),
        model=item.get("model"),
        effort=item.get("effort"),
        permission=item.get("permission") or "inherit",
        clamp_permission=bool(item.get("clamp_permission", False)),
        sandbox=bool(item.get("sandbox", False)),
        allow_fallback=bool(item.get("allow_fallback", False)),
        workdir=Path(item.get("workdir") or "."),
        isolation=isolation,
        background=False,
        resume=item.get("resume"),
        session=item.get("session"),
        timeout=item.get("timeout"),
        no_wall_timeout=bool(item.get("no_wall_timeout", False)),
        idle_timeout=item.get("idle_timeout"),
        ephemeral=bool(item.get("ephemeral", False)),
        transport=item.get("transport"),
        max_tool_calls=item.get("max_tool_calls"),
        max_tokens=item.get("max_tokens"),
        max_turns=item.get("max_turns"),
        max_budget_usd=item.get("max_budget_usd"),
        json_schema=item.get("json_schema"),
        dry_run=False,
        max_response_chars=raw_max_chars,
        max_depth=raw_max_depth,
        prompt=prompt,
        prompt_file=prompt_file,
    )


def _run_batch(args, registry, emit) -> int:
    if args.max_concurrent < 1:
        raise ValidationError("--max-concurrent must be at least 1")
    if args.max_response_chars < 0:
        raise ValidationError("--max-response-chars must be non-negative")
    raw_items = _parse_batch_specs(args.spec)
    caller = detect_caller_context(os.environ, registry=registry)
    # Validate every item before launching any subprocess.
    prepared_specs: list[tuple[str | None, SimpleNamespace, dict[str, Any]]] = []
    for idx, item in enumerate(raw_items):
        item_args = _batch_item_args(item, args.max_response_chars)
        plan = _prepare_call_plan(item_args, registry, caller)
        label = str(item["id"]) if item.get("id") is not None else None
        prepared_specs.append((label, item_args, plan))

    cancel_event = threading.Event()
    results: list[dict[str, Any] | None] = [None] * len(prepared_specs)

    def _slot_exception_receipt(
        label: str | None,
        item_args: SimpleNamespace,
        plan: dict[str, Any],
        exc: Exception,
        *,
        run_id: str | None = None,
        was_cancelled: bool = False,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": False,
            "state": "cancelled" if was_cancelled else "failed",
            "harness": plan["target"].harness,
            "model": plan["target"].model,
            "effort": plan["target"].effort,
            "workdir": str(plan["base_workdir"]),
            "isolation": item_args.isolation,
            "error_code": "cancelled" if was_cancelled else "batch_slot_exception",
            "error": f"{type(exc).__name__}: {exc}"[:300],
        }
        if run_id:
            out["run_id"] = run_id
        if label is not None:
            out["id"] = label
        return out

    def _run_slot(index: int, label: str | None, item_args: SimpleNamespace, plan: dict[str, Any]) -> dict[str, Any]:
        if cancel_event.is_set():
            return {
                "ok": False,
                "state": "cancelled",
                "skipped": True,
                "id": label,
                "harness": plan["target"].harness,
                "model": plan["target"].model,
                "error_code": "fail_fast_skipped",
                "error": "skipped after earlier batch failure (--fail-fast)",
            }
        rid: str | None = None
        try:
            rid, rdir, _ = _create_prepared_run(plan, item_args, caller)
            receipt = _execute_sync_run(rdir, cancel_event=cancel_event)
            bounded = apply_context_hygiene(receipt, max_response_chars=item_args.max_response_chars)
            if label is not None:
                bounded["id"] = label
            return bounded
        except Exception as exc:
            was_cancelled = cancel_event.is_set()
            if args.fail_fast:
                cancel_event.set()
            return _slot_exception_receipt(label, item_args, plan, exc, run_id=rid, was_cancelled=was_cancelled)

    workers = min(args.max_concurrent, len(prepared_specs))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending: dict[Any, int] = {}
        next_idx = 0
        while next_idx < len(prepared_specs) or pending:
            while next_idx < len(prepared_specs) and len(pending) < workers and not (args.fail_fast and cancel_event.is_set()):
                label, item_args, plan = prepared_specs[next_idx]
                fut = pool.submit(_run_slot, next_idx, label, item_args, plan)
                pending[fut] = next_idx
                next_idx += 1
            if args.fail_fast and cancel_event.is_set():
                while next_idx < len(prepared_specs):
                    label, item_args, plan = prepared_specs[next_idx]
                    results[next_idx] = _run_slot(next_idx, label, item_args, plan)
                    next_idx += 1
            if not pending:
                break
            done, _ = wait_futures(pending, return_when=FIRST_COMPLETED)
            for fut in done:
                idx = pending.pop(fut)
                try:
                    res = fut.result()
                except Exception as exc:
                    label, item_args, plan = prepared_specs[idx]
                    res = _slot_exception_receipt(label, item_args, plan, exc)
                results[idx] = res
                if args.fail_fast and not res.get("ok"):
                    cancel_event.set()

    ordered = [r for r in results if r is not None]
    succeeded = sum(1 for r in ordered if r.get("ok"))
    failed = sum(1 for r in ordered if not r.get("ok") and r.get("state") != "cancelled")
    cancelled = sum(1 for r in ordered if r.get("state") == "cancelled")
    any_uncertain = any(bool(r.get("uncertain")) for r in ordered)
    summary = {
        "ok": succeeded == len(ordered),
        "total": len(ordered),
        "succeeded": succeeded,
        "failed": failed,
        "cancelled": cancelled,
        "uncertain": any_uncertain,
        "runs": ordered,
    }
    emit(summary)
    if any_uncertain:
        return 6
    return 0 if summary["ok"] else 1


def _run_list(args, registry, emit) -> int:
    caller = detect_caller_context(os.environ, registry=registry)
    harnesses: list[dict[str, Any]] = []
    seen: set[str] = set()
    names = list(dict.fromkeys((*registry.list_harnesses(), *PRESETS)))
    for name in names:
        if not registry.has(name):
            continue
        host = registry.resolve(name)
        if host.name in seen or not isinstance(host, Harness):
            continue
        seen.add(host.name)
        entry: dict[str, Any] = {
            "name": host.name,
            "aliases": list(host.aliases),
            "family": host.family,
            "default_model": getattr(host.headless_run, "model", "") or (PRESETS[host.name].model if host.name in PRESETS else ""),
            "configured_models": list(registry.harness_models.get(host.name, ())),
            "builtin_model_patterns": list(BUILTIN_MODEL_PATTERNS.get(host.name, ())),
            "priority": registry.harness_priorities.get(host.name),
            "explicit_max_permission": registry.explicit_ceilings.get(host.name),
        }
        if not args.no_probe:
            report = host.diagnose()
            entry["kind"] = report.get("kind")
            entry["binary"] = report.get("binary")
            if report.get("binary"):
                entry["version"] = version_of(report["binary"])
            entry["auth"] = report.get("auth")
            if entry["kind"] == "cli" and not entry["binary"] and host.name not in registry.configured_names:
                continue
        harnesses.append(entry)

    agents = [{"name": name, **spec} for name, spec in sorted(registry.local_agents.items())]
    profiles = [
        {"name": name, "source": "local_reviewer" if name in registry.local_reviewers else "default", **spec}
        for name, spec in sorted({**DEFAULT_REVIEWER_PROFILES, **registry.local_reviewers}.items())
    ]
    return emit({"caller": asdict(caller), "harnesses": harnesses, "agents": agents, "profiles": profiles})


def run(args, emit) -> int:
    if args.action == "wait":
        return _run_wait(args, emit)
    if args.action == "runs":
        return emit({"runs": list_runs(state=args.state, limit=args.limit)})
    if args.action == "inspect":
        return emit(
            inspect_run(
                args.run_id,
                tail=args.tail,
                include_partial=args.include_partial,
                max_response_chars=args.max_response_chars,
            )
        )
    if args.action == "steer":
        prompt = args.prompt if args.prompt_file is None else args.prompt_file.expanduser().read_text(encoding="utf-8")
        return emit(steer_run(args.run_id, prompt))
    if args.action == "cancel":
        return _run_cancel(args, emit)
    if args.action == "gc":
        return emit(
            gc_runs(
                older_than_hours=args.older_than,
                remove_all=args.remove_all,
                force=args.force,
                dry_run=args.dry_run,
            )
        )
    registry = HarnessRegistry()
    if args.action == "whoami":
        return emit(asdict(detect_caller_context(os.environ, registry=registry)))
    if args.action == "list":
        return _run_list(args, registry, emit)
    if args.action == "batch":
        return _run_batch(args, registry, emit)
    return _run_call(args, registry, emit)
