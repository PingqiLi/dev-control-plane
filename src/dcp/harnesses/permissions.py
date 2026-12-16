"""Resolve headless permissions against the operator's machine-local ceiling."""
from dataclasses import dataclass, field
from pathlib import Path
import re
import shlex

from ..core.errors import ValidationError
from ..core.harness_policy import PERMISSIONS
from ..core.path_glob import matches_globs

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


_READ_KINDS = ("read", "search")
_FILE_KINDS = ("edit", "delete", "move")
_COMMAND_KEYS = {"command", "cmd", "shell", "script", "argv", "commandline"}
_MUTATION_KEYS = {"patch", "diff", "edit", "edits", "newtext", "newcontent", "replacement",
                  "write", "delete", "move", "append", "overwrite", "changes"}
_PATH_KEYS = {"file", "files", "filename", "filenames", "source", "destination", "target", "targets",
              "src", "dst", "dest", "from", "to", "directory", "dir", "cwd", "uri"}
_SECRET_PATH = re.compile(r"(?:^|/)(?:\.ssh|\.aws|\.gnupg|\.config/dcp|\.env(?:\.[^/]*)?|etc/shadow)(?:/|$)", re.I)
_DEV_PROGRAMS = {*_DEV_COMMANDS, "ruff", "mypy", "tox", "uvx", "poetry", "pip", "pip3", "npx",
                 "bun", "deno", "gcc", "clang", "cmake", "ninja", "gradle", "mvn", "dotnet",
                 "java", "ruby", "bundle", "rspec", "pwd", "echo", "printf", "grep", "sort", "uniq",
                 "cut", "diff", "test", "cd"}
_DANGEROUS_ENV_VARS = frozenset({
    "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT", "LD_DEBUG", "LD_DYNAMIC_WEAK",
    "PYTHONSTARTUP", "PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE",
    "NODE_OPTIONS", "NODE_PATH", "NODE_EXTRA_CA_CERTS",
    "PERL5OPT", "PERL5LIB", "PERLLIB",
    "RUBYOPT", "RUBYLIB",
    "BASH_ENV", "ENV", "IFS", "ZDOTDIR", "SHELLOPTS", "PS4",
    "GIT_EXEC_PATH", "GIT_SSH_COMMAND", "GIT_SSH", "GIT_EXTERNAL_DIFF",
    "GIT_TEMPLATE_DIR", "GIT_CONFIG", "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_ASKPASS",
    "GIT_DIR", "GIT_WORK_TREE",
    "PATH", "CDPATH", "HOME",
})
_DANGEROUS_ENV_PREFIXES = ("DYLD_", "LD_")
_GLUED_SHORT_OPTION_PATH = re.compile(r"^-[A-Za-z0-9]*([/~].*|\.\.(?:/.*)?)$")

# Check the whole invocation too, including nested command strings and wrappers.
_DANGEROUS = re.compile(
    r"(?<![\w.-])(?:sudo|doas|mkfs(?:\.\w+)?|dd|rm|shred|chmod|chown|shutdown|reboot)\b"
    r"|\bgit\b[^;&|\n]*\b(?:push|reset\s+--hard)\b"
    r"|\b(?:curl|wget)\b[^;\n]*\|\s*(?:\S*/)?(?:ba|z|da|k)?sh\b"
    r"|:\s*\(\s*\)\s*\{|(?:^|/)\.git(?:/|\b)|/etc/shadow\b", re.I,
)


@dataclass(frozen=True)
class ACPDecision:
    tool_kind: str
    decision: str
    reason_code: str


@dataclass
class _ToolInput:
    paths: list[str] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)
    mutating: bool = False

    def add_path(self, value):
        if not isinstance(value, str) or not value.strip() or len(value) > 4096 or len(self.paths) >= 256:
            raise ValueError("Invalid ACP target")
        self.paths.append(value)

    def inspect(self, raw):
        """Collect all targets, including both sides of moves and nested edit lists."""
        if isinstance(raw, list):
            for item in raw:
                self.inspect(item)
        elif isinstance(raw, dict):
            for key, value in raw.items():
                key = key.casefold().replace("_", "").replace("-", "")
                if key in _COMMAND_KEYS:
                    self.mutating = True
                    if isinstance(value, list) and all(isinstance(arg, str) for arg in value):
                        value = " ".join(value)
                    if not isinstance(value, str) or not value.strip():
                        raise ValueError("Invalid ACP command")
                    self.commands.append(value)
                elif key in _PATH_KEYS or key.endswith(("path", "paths", "file")):
                    for target in value if isinstance(value, list) else [value]:
                        if isinstance(target, dict):
                            before = len(self.paths)
                            self.inspect(target)
                            if len(self.paths) == before:
                                raise ValueError("Invalid ACP target")
                        else:
                            self.add_path(target)
                else:
                    if key in _MUTATION_KEYS:
                        self.mutating = True
                    self.inspect(value)

    @classmethod
    def parse(cls, tool):
        data = cls()
        raw = tool.get("rawInput", {})
        locations = tool.get("locations", [])
        content = tool.get("content", [])
        if not isinstance(raw, dict) or not isinstance(locations, list) or not isinstance(content, list):
            raise ValueError("Invalid ACP tool input")
        data.inspect(raw)
        for location in locations:
            data.add_path(location.get("path") if isinstance(location, dict) else None)
        for item in content:
            if not isinstance(item, dict) or item.get("type") != "content":
                data.mutating = True
                if not isinstance(item, dict) or item.get("type") != "diff":
                    raise ValueError("Unknown ACP content")
                data.add_path(item.get("path"))
        return data


class ACPPermissionEvaluator:
    """Evaluate one reported tool at a time. The grant has already passed the local ceiling."""

    def __init__(self, effective_permission: str, workdir: Path, allowed_paths: tuple[str, ...] = ()):
        if effective_permission not in PERMISSIONS:
            raise ValidationError("Invalid effective ACP permission")
        self.permission = effective_permission
        self.workdir = workdir.resolve()
        self.allowed_paths = tuple(allowed_paths)

    def _path_denial(self, value: str, *, read: bool = False) -> str | None:
        # Reject ambiguous targets rather than interpreting a URI or shell expansion as a filename.
        if "://" in value or "\\" in value or "\0" in value or value.startswith("$"):
            return "path_outside_workdir"
        path = Path(value).expanduser()
        target = self.workdir / path
        resolved = target.resolve()
        if read:
            if not resolved.is_relative_to(self.workdir) and (
                _SECRET_PATH.search(target.as_posix()) or _SECRET_PATH.search(resolved.as_posix())
            ):
                return "sensitive_path_denied"
            return None
        if ".." in path.parts or not resolved.is_relative_to(self.workdir):
            return "path_outside_workdir"
        relative = resolved.relative_to(self.workdir)
        if not relative.parts:
            return "unscoped_mutation_denied"
        # A link can redirect a write, or itself be the object of an unlink/rename.
        entry = target.parent.resolve() / target.name
        if not entry.is_relative_to(self.workdir):
            return "path_outside_workdir"
        paths = {relative, entry.relative_to(self.workdir)}
        if target.is_relative_to(self.workdir):
            paths.add(target.relative_to(self.workdir))
        if any(part.casefold() == ".git" for p in paths for part in p.parts):
            return "git_metadata_denied"
        if self.allowed_paths and not all(matches_globs(p.as_posix(), self.allowed_paths) for p in paths):
            return "path_outside_allowed_scope"
        return None

    def _safe_command(self, command: str) -> bool:
        if not command.strip() or len(command) > 16384 or any(c in command for c in "\0\n\r\x60$<>"):
            return False
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        words = list(lexer)
        if not words or _DANGEROUS.search(command) or _DANGEROUS.search(" ".join(words)):
            return False
        segment = []
        for word in [*words, ";"]:
            if word in (";", "&&", "||", "|"):
                if not segment or not self._safe_program(segment):
                    return False
                segment = []
            elif word and all(char in ";&|()" for char in word):
                return False
            else:
                segment.append(word)
        return True

    def _safe_command_token(self, token: str) -> bool:
        candidates = [token]
        if "=" in token:
            candidates.extend(token.split("="))
        expanded: list[str] = []
        for item in candidates:
            if not item:
                continue
            expanded.append(item)
            if item.startswith("-") and not item.startswith("--"):
                if match := _GLUED_SHORT_OPTION_PATH.match(item):
                    expanded.append(match.group(1))
                elif len(item) > 2 and item[1].isalpha():
                    expanded.append(item[2:])
        for cand in expanded:
            if _SECRET_PATH.search(cand) or ".." in Path(cand).parts:
                return False
            if cand.startswith(("/", "~")) and not Path(cand).expanduser().resolve().is_relative_to(self.workdir):
                return False
        return True

    def _safe_program(self, words: list[str]) -> bool:
        while words and re.match(r"^[A-Za-z_]\w*=", words[0]):
            key, _, val = words[0].partition("=")
            upper_key = key.upper()
            if upper_key in _DANGEROUS_ENV_VARS or upper_key.startswith(_DANGEROUS_ENV_PREFIXES):
                return False
            if val:
                val_parts = val.split(":") if "://" not in val else [val]
                if not all(self._safe_command_token(part) for part in (val, *val_parts) if part):
                    return False
            words = words[1:]
        if not words:
            return False
        program = Path(words[0]).name
        for word in words[1:]:
            if not self._safe_command_token(word):
                return False
        if self.permission == "workspace_full":
            return True
        if program == "git":
            return len(words) > 1 and words[1] in _GIT_READS and (
                words[1] != "branch" or all(arg in ("--list", "-a", "-r", "--show-current") for arg in words[2:])
            )
        return program in _DEV_PROGRAMS

    def evaluate(self, tool: dict) -> ACPDecision:
        kind = tool.get("kind")
        if kind not in (*_READ_KINDS, *_FILE_KINDS, "execute"):
            kind = "unknown"
        try:
            reason = self._denial(kind, tool)
        except (ValueError, RuntimeError, OSError, OverflowError):
            # Malformed inputs, bad shell quoting and unresolvable links cannot authorize a tool.
            reason = "readonly_mutation_denied" if self.permission == "readonly" else "invalid_tool_input"
        if reason:
            return ACPDecision(kind, "deny", reason)
        return ACPDecision(kind, "allow", f"{self.permission}_allowed")

    def _denial(self, kind, tool):
        read = kind in _READ_KINDS
        if self.permission == "readonly" and not read:
            return "readonly_mutation_denied"
        if kind == "unknown":
            return "unknown_tool_denied"
        data = _ToolInput.parse(tool)
        title = tool.get("title", "")
        if not isinstance(title, str):
            return "invalid_tool_input"
        if read:
            if data.mutating:
                return "readonly_mutation_denied"
            # Some agents put the only filename in the display title.
            data.paths.extend(word for word in title.split() if _SECRET_PATH.search(word))
        elif kind == "execute":
            commands = data.commands or [title]
            if not all(self._safe_command(cmd) for cmd in commands):
                return "destructive_command_denied"
        elif data.commands or not data.paths:
            return "unscoped_mutation_denied"
        for value in data.paths:
            if reason := self._path_denial(value, read=read):
                return reason
        return None
