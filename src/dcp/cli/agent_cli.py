"""Unified subagent invocation CLI (`dcp agent call` / `list` / `whoami`)."""

from __future__ import annotations

from dataclasses import asdict
import json
import os
from pathlib import Path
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
from .errors import emit_error

_FALLBACK_TRIGGERS = (
    "cli_unavailable",
    "cli launch failed",
    "authentication",
    "not authenticated",
    "quota",
    "rate limit",
    "not recognized as a known model",
)


def register(sub) -> None:
    agent = sub.add_parser("agent", help="invoke subagents with caller permission passthrough and model routing")
    actions = agent.add_subparsers(dest="action", required=True)

    call = actions.add_parser("call", help="run one subagent turn with inherited caller permissions")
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
    call.add_argument("--timeout", type=int, metavar="SEC", help="timeout in seconds")
    call.add_argument("--session", help="existing subagent session or conversation ID to resume")
    call.add_argument("--json-schema", type=Path, metavar="PATH", help="JSON schema file for structured output")
    call.add_argument("--dry-run", action="store_true", help="resolve caller, target, permission and argv without launching")
    call.add_argument(
        "--max-depth",
        type=int,
        default=DEFAULT_MAX_CALL_DEPTH,
        help=f"maximum nested agent call depth (default: {DEFAULT_MAX_CALL_DEPTH})",
    )
    source = call.add_mutually_exclusive_group(required=True)
    source.add_argument("--prompt")
    source.add_argument("--prompt-file", type=Path, metavar="PATH")

    ls = actions.add_parser("list", help="list available harnesses, model patterns, aliases and caller context")
    ls.add_argument("--no-probe", action="store_true", help="skip executable auth probes for faster output")

    actions.add_parser("whoami", help="inspect the current calling session and its resolved permission tier")


def _can_fallback(result: dict[str, Any]) -> bool:
    if result.get("ok") or result.get("uncertain") or result.get("cancelled"):
        return False
    if result.get("error_code") == "tool_permission_denied":
        return False
    err = str(result.get("error") or "").casefold()
    return any(tok in err for tok in _FALLBACK_TRIGGERS)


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


def _run_once(registry, target, *, caller, args, workdir: Path, prompt: str, schema: dict[str, Any] | None):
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
    host = registry.resolve(target.harness)
    timeout_sec = args.timeout if args.timeout is not None else target.timeout_sec
    extra_env = _child_env(caller, grant)
    raw_result = host.headless_run.run(
        permission=grant.effective_permission,
        clamp_permission=args.clamp_permission,
        prompt=prompt,
        workdir=workdir,
        model=target.model or None,
        effort=target.effort,
        session_id=args.session or "",
        force_sandbox=args.sandbox,
        timeout_sec=timeout_sec,
        json_schema=schema,
        ceiling_override=grant.ceiling,
        disable_dcp_config=True,
        extra_env=extra_env,
        dry_run=args.dry_run,
    )
    return grant, raw_result


def _format_receipt(target, grant, caller, raw_result: dict[str, Any], *, workdir: Path, sandbox: bool,
                    fallback_from: str | None = None) -> dict[str, Any]:
    perm_doc = {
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
    common: dict[str, Any] = {
        "ok": bool(raw_result.get("ok")),
        "harness": target.harness,
        "model": target.model,
        "effort": target.effort,
        "target_source": target.source,
        "profile": target.profile_name,
        "workdir": str(workdir),
        "sandbox": bool(sandbox),
        "depth": caller.depth + 1,
        "permission": perm_doc,
    }
    if fallback_from:
        common["fallback_from"] = fallback_from
    if raw_result.get("dry_run"):
        return {
            **common,
            "dry_run": True,
            "session_id": raw_result.get("session_id"),
            "argv": raw_result.get("argv", []),
            "env_keys": raw_result.get("env_keys", []),
            "stdin_present": bool(raw_result.get("stdin_present")),
            "error": raw_result.get("error"),
        }
    return {
        **common,
        "session_id": raw_result.get("session_id"),
        "response": raw_result.get("response", ""),
        "structured_output": raw_result.get("structured_output"),
        "denied_actions": raw_result.get("denied_actions") or [],
        "usage": raw_result.get("usage"),
        "elapsed_s": raw_result.get("elapsed_s"),
        "exit_code": raw_result.get("returncode"),
        "uncertain": bool(raw_result.get("uncertain")),
        "error_code": raw_result.get("error_code"),
        "error": raw_result.get("error"),
    }


def _run_call(args, registry, emit) -> int:
    workdir = args.workdir.expanduser().resolve()
    if not workdir.is_dir():
        raise ValidationError(f"--workdir must be a directory: {workdir}")
    prompt = args.prompt if args.prompt_file is None else args.prompt_file.expanduser().read_text(encoding="utf-8")
    if not prompt.strip():
        raise ValidationError("prompt must not be empty")
    if args.timeout is not None and args.timeout <= 0:
        raise ValidationError("--timeout must be positive")
    schema = None
    if args.json_schema is not None:
        schema = json.loads(args.json_schema.expanduser().read_text(encoding="utf-8"))
        if not isinstance(schema, dict):
            raise ValidationError("--json-schema must contain a JSON object")

    caller = detect_caller_context(os.environ, registry=registry)
    primary = resolve_agent_target(
        registry,
        target=args.target,
        harness=args.harness,
        model=args.model,
        effort=args.effort,
    )
    grant, raw = _run_once(registry, primary, caller=caller, args=args, workdir=workdir, prompt=prompt, schema=schema)
    chosen = primary
    fallback_from = None

    if args.allow_fallback and not args.dry_run and primary.fallbacks and _can_fallback(raw):
        for fb_spec in primary.fallbacks:
            try:
                fb_target = resolve_agent_target(registry, target=fb_spec, effort=args.effort)
                fb_grant, fb_raw = _run_once(
                    registry, fb_target, caller=caller, args=args, workdir=workdir, prompt=prompt, schema=schema
                )
            except ValidationError:
                continue
            chosen, grant, raw, fallback_from = fb_target, fb_grant, fb_raw, f"{primary.harness}:{primary.model}"
            if fb_raw.get("ok") or not _can_fallback(fb_raw):
                break

    receipt = _format_receipt(
        chosen, grant, caller, raw, workdir=workdir, sandbox=args.sandbox, fallback_from=fallback_from
    )
    if not receipt["ok"]:
        code = "uncertain" if receipt.get("uncertain") else (receipt.get("error_code") or "agent_call_failed")
        return emit_error(code, receipt.get("error") or "agent call failed", details=receipt)
    return emit(receipt)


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

    agents = [
        {"name": name, **spec}
        for name, spec in sorted(registry.local_agents.items())
    ]
    profiles = [
        {"name": name, "source": "local_reviewer" if name in registry.local_reviewers else "default", **spec}
        for name, spec in sorted({**DEFAULT_REVIEWER_PROFILES, **registry.local_reviewers}.items())
    ]
    return emit({"caller": asdict(caller), "harnesses": harnesses, "agents": agents, "profiles": profiles})


def run(args, emit) -> int:
    registry = HarnessRegistry()
    if args.action == "whoami":
        caller = detect_caller_context(os.environ, registry=registry)
        return emit(asdict(caller))
    if args.action == "list":
        return _run_list(args, registry, emit)
    return _run_call(args, registry, emit)
