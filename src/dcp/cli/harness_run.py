"""Run one headless turn through the machine-local harness registry."""
import json
import os
from pathlib import Path

from ..core.errors import ValidationError
from ..core.harness_policy import EFFORTS, PERMISSIONS
from ..harnesses.caller import detect_caller_context, resolve_agent_permission
from ..harnesses.permissions import DEFAULT_MAX_PERMISSION
from .errors import emit_error


def register(actions):
    parser = actions.add_parser("run", help="run one prompt through a local harness")
    parser.add_argument("--harness", required=True, help="registered name or alias")
    parser.add_argument("--permission", choices=(*PERMISSIONS, "inherit"), default="readonly", help="default: readonly")
    parser.add_argument("--clamp-permission", action="store_true", help="allow downgrade to the local ceiling")
    parser.add_argument("--model")
    parser.add_argument("--effort", choices=EFFORTS, default="")
    parser.add_argument("--session", default="", help="existing session or conversation ID to resume")
    parser.add_argument("--sandbox", action="store_true", help="enforce OS terminal sandbox even at workspace_full")
    parser.add_argument("--dry-run", action="store_true", help="resolve permission and argv without launching")
    parser.add_argument("--workdir", type=Path, default=Path("."), help="working directory (default: current)")
    parser.add_argument("--timeout", type=int, metavar="SEC")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--prompt")
    source.add_argument("--prompt-file", type=Path, metavar="PATH")
    parser.add_argument("--json-schema", type=Path, metavar="PATH", help="JSON object describing the response")


def run(args, registry, emit):
    host = registry.resolve(args.harness)
    workdir = args.workdir.expanduser().resolve()
    if not workdir.is_dir():
        raise ValidationError(f"--workdir must be a directory: {workdir}")
    prompt = args.prompt if args.prompt_file is None else args.prompt_file.expanduser().read_text(encoding="utf-8")
    if not prompt.strip():
        raise ValidationError("prompt must not be empty")
    schema = None
    if args.json_schema is not None:
        schema = json.loads(args.json_schema.expanduser().read_text(encoding="utf-8"))
        if not isinstance(schema, dict):
            raise ValidationError("--json-schema must contain a JSON object")
    caller = detect_caller_context(os.environ, registry=registry)
    explicit_ceiling = (
        registry.explicit_ceilings.get(host.name)
        if args.permission == "inherit"
        else getattr(host.headless_run, "max_permission", DEFAULT_MAX_PERMISSION)
    )
    grant = resolve_agent_permission(
        args.permission,
        caller=caller,
        explicit_ceiling=explicit_ceiling,
        clamp=args.clamp_permission,
        harness=host.name,
    )
    run_kwargs = dict(
        prompt=prompt,
        workdir=workdir,
        model=args.model,
        effort=args.effort,
        session_id=args.session,
        force_sandbox=args.sandbox,
        timeout_sec=args.timeout,
        json_schema=schema,
        dry_run=args.dry_run,
        permission=grant.effective_permission,
        clamp_permission=args.clamp_permission,
        ceiling_override=grant.ceiling,
        disable_dcp_config=True,
        extra_env={
            "DCP_CALL_DEPTH": str(caller.depth + 1),
            "DCP_CALLER_PERMISSION": grant.effective_permission,
        },
    )
    result = host.headless_run.run(**run_kwargs)
    receipt = {
        "harness": host.name,
        **result,
        "requested_permission": grant.requested_permission,
        "effective_permission": grant.effective_permission,
        "ceiling": grant.ceiling,
        "clamped": grant.clamped,
    }
    if not result["ok"]:
        code = "uncertain" if result.get("uncertain") else (result.get("error_code") or "harness_run_failed")
        return emit_error(code, result["error"], details=receipt)
    return emit(receipt)
