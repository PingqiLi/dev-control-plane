"""Resolve headless permissions against the operator's machine-local ceiling."""
from dataclasses import dataclass

from ..core.errors import ValidationError
from ..core.harness_policy import PERMISSIONS

PERMISSION_LEVELS = {name: level for level, name in enumerate(PERMISSIONS)}
DEFAULT_MAX_PERMISSION = "workspace_dev"


@dataclass(frozen=True)
class PermissionGrant:
    requested_permission: str
    effective_permission: str
    ceiling: str
    clamped: bool


def resolve_permission(requested: str, *, ceiling: str = DEFAULT_MAX_PERMISSION,
                       clamp: bool = False, harness: str = "harness") -> PermissionGrant:
    """Canonicalize legacy requests and reject excess privileges before choosing a command."""
    if requested == "workspace_write":
        requested = "workspace_dev"
    if requested not in PERMISSIONS:
        raise ValidationError(f"{harness}: invalid requested permission {requested!r}")
    if ceiling not in PERMISSIONS:
        raise ValidationError(f"{harness}: invalid max_permission ceiling {ceiling!r}")
    exceeds = PERMISSION_LEVELS[requested] > PERMISSION_LEVELS[ceiling]
    if exceeds and not clamp:
        raise ValidationError(f"{harness}: requested permission {requested} exceeds max_permission ceiling {ceiling}")
    return PermissionGrant(requested, ceiling if exceeds else requested, ceiling, exceeds)


_DEV_COMMANDS = (
    "pytest", "python", "python3", "uv", "npm", "pnpm", "yarn", "node", "go", "cargo", "make",
    "rg", "ls", "cat", "head", "tail", "wc",
)
_GIT_READS = ("status", "diff", "log", "show", "rev-parse", "ls-files", "grep", "branch")

AGY_WORKSPACE_DEV_SETTINGS = {
    "permissions": {
        "allow": [
            "read_file(.)", "edit_file(.)", "write_file(.)",
            *(f"command({cmd}{args})" for cmd in _DEV_COMMANDS for args in ("", " *")),
            *(f"command(git {cmd}*)" for cmd in _GIT_READS),
        ],
        "deny": [
            "command(rm -rf /*)", "command(git push *)", "command(git reset --hard*)", "command(sudo *)",
            "invoke_subagent", "define_subagent", "swarm", "schedule", "run_workflow",
            "browser_subagent", "open_browser_url", "generate_image",
        ],
    }
}
