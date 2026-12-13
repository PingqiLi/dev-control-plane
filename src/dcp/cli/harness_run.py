"""Run one headless turn through the machine-local harness registry."""
import json
from pathlib import Path

from ..core.errors import ValidationError
from ..core.harness_policy import PERMISSIONS
from .errors import emit_error


def register(actions):
    parser = actions.add_parser("run", help="run one prompt through a local harness")
    parser.add_argument("--harness", required=True, help="registered name or alias")
    parser.add_argument("--permission", choices=PERMISSIONS, default="readonly", help="default: readonly")
    parser.add_argument("--clamp-permission", action="store_true", help="allow downgrade to the local ceiling")
    parser.add_argument("--model")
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
    result = host.headless_run.run(permission=args.permission, clamp_permission=args.clamp_permission,
                                   prompt=prompt, workdir=workdir, model=args.model,
                                   timeout_sec=args.timeout, json_schema=schema)
    receipt = {"harness": host.name, **result}
    if not result["ok"]:
        return emit_error("uncertain" if result.get("uncertain") else "harness_run_failed",
                          result["error"], details=receipt)
    return emit(receipt)
