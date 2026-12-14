"""Operator-selectable CLI defaults. Only the catalog can supply probe commands."""
from dataclasses import dataclass
import os
from pathlib import Path
import shutil

from ..core.harness_policy import BUILTINS, validate_harnesses
from ..core.reviewer_defaults import DEFAULT_REVIEWER_PROFILES
from .permissions import DEFAULT_MAX_PERMISSION


@dataclass(frozen=True)
class AuthProbe:
    fix_hint: str
    env: tuple[str, ...] = ()
    files: tuple[str, ...] = ()
    status_args: tuple[str, ...] = ()


@dataclass(frozen=True)
class Preset:
    name: str
    family: str
    binaries: tuple[str, ...]
    session_env: str
    model: str
    readonly_cmd: tuple[str, ...]
    write_cmd: tuple[str, ...]
    env_allowlist: tuple[str, ...]
    auth: AuthProbe
    aliases: tuple[str, ...] = ()
    full_cmd: tuple[str, ...] = ()

    def declaration(self) -> dict:
        """Return fresh TOML-compatible defaults, keeping native invocation builders intact."""
        if self.name in BUILTINS:
            return {"family": self.family}
        return {
            "family": self.family, "aliases": list(self.aliases), "session_env": self.session_env,
            "readonly_cmd": list(self.readonly_cmd), "write_cmd": list(self.write_cmd),
            "env_allowlist": list(self.env_allowlist), "model": self.model,
        }


_GOOGLE = ("GEMINI_API_KEY", "GOOGLE_API_KEY")
_PROVIDERS = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", *_GOOGLE)
_CATALOG = (
    Preset(
        "gemini-cli", "gemini", ("gemini", "gemini-cli"), "GEMINI_SESSION_ID", "gemini-2.5-pro",
        ("gemini", "--approval-mode", "plan", "--model", "{model}", "--output-format", "json", "-p", "{prompt}"),
        ("gemini", "--approval-mode", "auto_edit", "--model", "{model}", "-p", "{prompt}"),
        _GOOGLE, AuthProbe("Sign in with gemini or set GEMINI_API_KEY.", _GOOGLE, (".gemini/oauth_creds.json",)),
        aliases=("gemini",),
    ),
    Preset(
        "opencode", "other", ("opencode",), "OPENCODE_SESSION_ID", "openai/gpt-5",
        ("opencode", "run", "--agent", "plan", "--model", "{model}", "--", "{prompt}"),
        ("opencode", "run", "--agent", "build", "--model", "{model}", "--", "{prompt}"),
        (*_PROVIDERS, "OPENCODE_API_KEY", "XDG_DATA_HOME", "XDG_CONFIG_HOME"),
        AuthProbe("Run opencode auth login or set a provider API key.", (*_PROVIDERS, "OPENCODE_API_KEY"),
                  (".local/share/opencode/auth.json",)),
    ),
    Preset(
        "copilot", "other", ("copilot",), "COPILOT_SESSION_ID", "gpt-5",
        ("copilot", "--silent", "--allow-tool", "read", "--deny-tool", "write", "--deny-tool", "shell",
         "--model", "{model}", "-p", "{prompt}"),
        ("copilot", "--allow-tool", "write", "--allow-tool", "read", "--model", "{model}", "-p", "{prompt}"),
        ("COPILOT_GITHUB_TOKEN",),
        AuthProbe("Sign in with copilot or set COPILOT_GITHUB_TOKEN.", ("COPILOT_GITHUB_TOKEN",),
                  (".copilot/hosts.json",)),
    ),
    Preset(
        "cursor-agent", "other", ("cursor-agent",), "CURSOR_SESSION_ID", "auto",
        ("cursor-agent", "--print", "--mode", "ask", "--output-format", "json", "--model", "{model}", "--", "{prompt}"),
        ("cursor-agent", "--print", "--model", "{model}", "--", "{prompt}"),
        ("CURSOR_API_KEY",), AuthProbe("Run cursor-agent login or set CURSOR_API_KEY.",
                                      ("CURSOR_API_KEY",), status_args=("status",)),
    ),
    Preset(
        "aider", "other", ("aider",), "AIDER_SESSION_ID", "gpt-4o",
        ("aider", "--chat-mode", "ask", "--no-auto-commits", "--no-pretty", "--no-stream",
         "--model", "{model}", "--message", "{prompt}"),
        ("aider", "--no-auto-commits", "--model", "{model}", "--message", "{prompt}"),
        _PROVIDERS, AuthProbe("Set the selected provider's API key, e.g. OPENAI_API_KEY.", _PROVIDERS),
    ),
    # Native readers supply additional dynamic settings, schema and output handling.
    Preset(
        "codex", "gpt", ("codex",), "CODEX_THREAD_ID", DEFAULT_REVIEWER_PROFILES["codex_astra_high"]["model"],
        ("codex", "exec", "--sandbox", "read-only", "--ephemeral", "-C", "{workdir}", "{prompt}"),
        ("codex", "exec", "--json", "--sandbox", "workspace-write", "-C", "{workdir}", "{prompt}"),
        ("CODEX_HOME", "OPENAI_API_KEY"), AuthProbe("Run codex login.", status_args=("login", "status")),
        full_cmd=("codex", "exec", "--json", "--sandbox", "danger-full-access", "-C", "{workdir}", "{prompt}"),
    ),
    Preset(
        "claude-code", "claude", ("claude",), "CLAUDE_CODE_SESSION_ID", "sonnet",
        ("claude", "--print", "--tools", "Read,Grep,Glob", "--output-format", "json"),
        ("claude", "--print", "--output-format", "json", "--permission-mode", "acceptEdits",
         "--allowedTools", "Read,Edit,Write,Grep,Glob,Bash", "{prompt}"),
        ("ANTHROPIC_API_KEY", "CLAUDE_CONFIG_DIR"),
        AuthProbe("Run claude auth login or set ANTHROPIC_API_KEY.", ("ANTHROPIC_API_KEY",),
                  status_args=("auth", "status")), aliases=("claude",),
        full_cmd=("claude", "--print", "--output-format", "json", "--permission-mode",
                  "bypassPermissions", "{prompt}"),
    ),
    Preset(
        "antigravity", "gemini", ("agy",), "ANTIGRAVITY_CONVERSATION_ID",
        DEFAULT_REVIEWER_PROFILES["gemini_neon_high"]["model"],
        ("agy", "--sandbox", "--disable-slash-commands", "--mode", "plan", "--print", "{prompt}"),
        ("agy", "--mode", "auto", "--sandbox", "--disable-slash-commands", "--settings", "{settings_path}",
         "--output-format", "json", "--print-timeout", "{timeout_sec}s", "--print", "{prompt}"),
        _GOOGLE, AuthProbe("Run agy login.", _GOOGLE, (".gemini/antigravity-cli/antigravity-oauth-token",)),
        aliases=("agy",),
        full_cmd=("agy", "--mode", "auto", "--dangerously-skip-permissions", "--disable-slash-commands",
                  "--output-format", "json", "--print-timeout", "{timeout_sec}s", "--print", "{prompt}"),
    ),
)
PRESETS = {preset.name: preset for preset in _CATALOG}


def antigravity_acp_settings() -> dict:
    """Opt-in machine-local declaration, separate from automatic CLI discovery."""
    preset = PRESETS["antigravity"]
    return {"acp_cmd": [preset.binaries[0], "acp"], "family": preset.family,
            "max_permission": DEFAULT_MAX_PERMISSION}


def find_binary(binaries: tuple[str, ...]) -> str | None:
    """Search PATH first, then a bounded set of per-user installation directories."""
    for binary in binaries:
        if found := shutil.which(binary):
            return str(Path(found).absolute())
    home = Path.home()
    for directory in (".local/bin", ".opencode/bin", ".npm-global/bin", ".volta/bin",
                      ".local/share/fnm/aliases/default/bin", ".bun/bin", "bin"):
        for binary in binaries:
            path = home / directory / binary
            if path.is_file() and os.access(path, os.X_OK):
                return str(path)
    return None


def preset_settings(preset, settings, reserved):
    defaults = preset.declaration()
    defaults["aliases"] = [a for a in preset.aliases if a not in reserved]
    if "wire_format" in settings or "api_base" in settings:
        # A local HTTP replacement has no CLI capabilities.
        defaults = {"aliases": defaults["aliases"]}
    elif settings.keys() & {"readonly_cmd", "write_cmd", "dev_cmd", "full_cmd", "acp_cmd"}:
        # Never grant credentials or extra execution modes to an existing custom command.
        defaults = {k: defaults[k] for k in ("aliases", "family")}
    elif "binary" not in settings and (binary := find_binary(preset.binaries)):
        defaults["binary"] = binary
    merged = {**defaults, **settings}
    validate_harnesses({preset.name: merged}, machine_local=True)
    return merged
