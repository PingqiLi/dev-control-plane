"""Keep task credentials inside the client until explicitly requested by a machine."""
from contextlib import contextmanager
from contextvars import ContextVar
import re

# Different commands share emitters, including machine-only notification leases.
# Scope this to one invocation, including nested local clients and error handling.
_command = ContextVar("receipt_command", default=None)
_TASK_COMMANDS = {"task", "status", "operations", "land", "verify", "deliver", "recover", "worktree", "project"}
_TOKEN_ARG = re.compile(r"""(--claim-token(?:=|\s+))(?:"[^"]*"|'[^']*'|[^\s,;]+)""")
_TOKEN_FIELD = re.compile(r"""(["']?\bclaim_token["']?\s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s,;}]+)""")


@contextmanager
def command_scope(args):
    current = _command.set(args)
    try:
        yield
    finally:
        _command.reset(current)


def _sensitive_key(key):
    return isinstance(key, str) and (key == "claim_token" or key.endswith("_claim_token"))


def _tokens(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():
            if _sensitive_key(key) and isinstance(value, str) and value:
                yield value
            else:
                yield from _tokens(value)
    elif isinstance(obj, (tuple, list)):
        for item in obj:
            yield from _tokens(item)


def public_receipt(data, *, error=False):
    """Project after binding and verification. Never mutate the server receipt."""
    args = _command.get()
    if not error and args and (args.command not in _TASK_COMMANDS or getattr(args, "raw", False)):
        return data
    secrets = set(_tokens(data))
    if supplied := getattr(args, "claim_token", None):
        secrets.add(supplied)

    def project(obj):
        if isinstance(obj, dict):
            return {k: project(v) for k, v in obj.items() if not _sensitive_key(k)}
        if isinstance(obj, (list, tuple)):
            return [project(v) for v in obj]
        if isinstance(obj, str):
            for secret in secrets:
                if obj == secret:
                    return "[redacted]"
                if len(secret) >= 8:
                    obj = obj.replace(secret, "[redacted]")
            if "claim-token" in obj or "claim_token" in obj:
                obj = _TOKEN_ARG.sub(r"\1[redacted]", obj)
                obj = _TOKEN_FIELD.sub(r"\1[redacted]", obj)
        return obj

    return project(data)
