"""Validation shared by machine-local TOML and project manifests."""
import math
import os
import tomllib
from pathlib import Path
import re
import shlex
from string import Formatter
from urllib.parse import urlsplit

from .errors import ValidationError
from .schema import require

ALIASES = {"agy": "antigravity", "claude": "claude-code"}
BUILTINS = ("antigravity", "claude-code", "codex", "generic", "http_llm")
PERMISSIONS = ("readonly", "workspace_dev", "workspace_full")
EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")
_RUN_COMMANDS = ("readonly_cmd", "write_cmd", "dev_cmd", "full_cmd")
NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")
SESSION_ADDRESS = re.compile(r"(?:[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}|%[0-9]{1,16})")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_RUN = {"prompt", "model", "workdir", "schema_path", "json_schema", "output_file", "effort", "timeout_sec"}
_ACP = {"model", "workdir", "effort", "timeout_sec", "mode"}
_WAKE = {"thread", "session_id", "prompt", "project_id", "message_id"}
_HTTP = {"wire_format", "api_base", "api_key_env", "model", "timeout_sec", "json_schema"}


def canonical_name(value, declarations=None):
    key = value.strip().casefold()
    if key in BUILTINS:
        return key
    if key in ALIASES:
        return ALIASES[key]
    for name, spec in (declarations or {}).items():
        if name == key or key in spec.get("aliases", ()):
            return name
    return value.strip()


_METADATA = {"family", "aliases", "session_env", "hook_format", "model", "timeout_sec", "idle_timeout_sec", "transport", "json_schema"}
_LOCAL_FIELDS = _HTTP | _METADATA | {
    "binary", *_RUN_COMMANDS, "max_permission", "wake_cmd", "wake_driver", "wake_url",
    "wake_mode", "env_allowlist", "http_llm", "session_check_cmd", "acp_cmd", "acp_wake_enabled",
    "models", "priority",
}
_AGENT_FIELDS = {
    "harness", "model", "effort", "aliases", "fallback", "timeout_sec", "idle_timeout_sec",
    "transport", "max_tool_calls", "max_tokens", "max_turns", "max_budget_usd",
    "max_permission", "description",
}


def validate_harnesses(config, *, machine_local=False):
    require(isinstance(config, dict), "harnesses must be a table")
    names = set(BUILTINS) | set(ALIASES) | set(config)
    for name, spec in config.items():
        require(isinstance(name, str) and NAME.fullmatch(name) and name not in ALIASES,
                f"invalid harness name: {name!r}")
        require(isinstance(spec, dict), f"harnesses.{name} must be a table")
        allowed = _LOCAL_FIELDS if machine_local else _METADATA
        require(not (set(spec) - allowed), f"harnesses.{name}: unknown fields {set(spec) - allowed}")
        if "http_llm" in spec:
            http = spec["http_llm"]
            require(isinstance(http, dict) and not (set(http) - _HTTP), "invalid http_llm configuration")
            require(not (set(http) & set(spec)), "duplicate HTTP configuration")
        fields = {**spec, **spec.get("http_llm", {})}
        for key in ("family", "model", "binary"):
            if key in fields:
                require(isinstance(fields[key], str) and fields[key].strip(), f"{key} must be nonempty text")
        for key in ("aliases", "env_allowlist"):
            values = fields.get(key, [])
            pattern = NAME if key == "aliases" else ENV_NAME
            require(isinstance(values, list) and all(isinstance(v, str) and pattern.fullmatch(v) for v in values),
                    f"invalid {key}")
            if key == "aliases":
                for alias in values:
                    require(alias not in names, f"duplicate harness alias {alias}")
                    names.add(alias)
        for key in ("api_key_env", "session_env"):
            if key in fields:
                require(isinstance(fields[key], str) and ENV_NAME.fullmatch(fields[key]), f"invalid {key}")
        if "models" in fields:
            models = fields["models"]
            require(
                isinstance(models, list)
                and all(isinstance(m, str) and m.strip() and "\0" not in m and "\n" not in m for m in models),
                "invalid models",
            )
        if "priority" in fields:
            prio = fields["priority"]
            require(type(prio) is int and -10000 <= prio <= 10000, "invalid priority")
        if "timeout_sec" in fields:
            val = fields["timeout_sec"]
            require(type(val) in (int, float) and math.isfinite(val) and val > 0, "invalid timeout_sec")
        if "idle_timeout_sec" in fields:
            val = fields["idle_timeout_sec"]
            require(type(val) in (int, float) and math.isfinite(val) and val >= 0, "invalid idle_timeout_sec")
        if "json_schema" in fields:
            require(isinstance(fields["json_schema"], dict), "json_schema must be a table")
        for key, choices in (
            ("max_permission", PERMISSIONS),
            ("hook_format", (*BUILTINS[:4], "claude", "agy")),
            ("wake_mode", ("hook_only", "external_queue", "observed_wake")),
            ("wake_driver", ("command", "tmux", "webhook", "acp")),
            ("wire_format", ("openai", "anthropic", "gemini")),
            ("transport", ("auto", "protocol", "cli")),
        ):
            require(key not in fields or fields[key] in choices, f"invalid {key}")
        for key in ("api_base", "wake_url"):
            if key in fields:
                value = fields[key]
                require(isinstance(value, str), f"invalid {key}")
                try:
                    url = urlsplit(value)
                except ValueError:
                    require(False, f"invalid {key}")
                require(url.scheme in ("http", "https") and url.hostname
                        and url.username is None and url.password is None and not url.query and not url.fragment,
                        f"invalid {key}")
        require(not ("dev_cmd" in fields and "write_cmd" in fields), "choose either dev_cmd or write_cmd")
        for key in (*_RUN_COMMANDS, "wake_cmd", "session_check_cmd", "acp_cmd"):
            if key not in fields:
                continue
            cmd = fields[key]
            try:
                parts = shlex.split(cmd) if isinstance(cmd, str) else cmd
                require(isinstance(parts, list) and parts and all(isinstance(p, str) and p and "\0" not in p for p in parts),
                        f"invalid {key} argv")
                require(parts[0].strip() and "{" not in parts[0] and "}" not in parts[0], f"invalid {key} executable")
                valid = _WAKE if key == "wake_cmd" else _RUN
                if key == "acp_cmd":
                    valid = _ACP
                if key == "session_check_cmd":
                    valid = {"session_id", "thread"}
                for part in parts:
                    for _, field, fmt, conv in Formatter().parse(part):
                        require(field is None or (field in valid and not fmt and not conv), f"invalid {key} placeholder")
            except ValueError:
                require(False, f"invalid {key} template")
        is_http = name == "http_llm" or "http_llm" in fields or "wire_format" in fields or "api_base" in fields
        if "acp_cmd" in fields:
            require(not is_http, "acp_cmd cannot be combined with HTTP configuration")
            require(not ((set(_RUN_COMMANDS) | {"binary"}) & set(fields)),
                    "acp_cmd replaces readonly_cmd, write_cmd and binary")
        if is_http:
            require(not set(_RUN_COMMANDS).intersection(fields), "HTTP harnesses only support HTTP readonly runs")
        else:
            require("api_key_env" not in fields, "HTTP options require an HTTP harness")
        driver = fields.get("wake_driver")
        if "acp_wake_enabled" in fields:
            enabled = fields["acp_wake_enabled"]
            require(type(enabled) is bool and "acp_cmd" in fields, "acp_wake_enabled requires a boolean and acp_cmd")
            require(driver is None or enabled == (driver == "acp"), "acp_wake_enabled conflicts with wake_driver")
            if enabled:
                driver = "acp"
        if driver == "acp":
            require("acp_cmd" in fields, "ACP wake requires acp_cmd")
            require(fields.get("wake_mode") != "hook_only", "hook_only cannot configure ACP wake")
        require("wake_url" not in fields or driver == "webhook", "wake_url requires webhook driver")
        require("wake_cmd" not in fields or driver in (None, "command"), "wake_cmd requires command driver")
        require(fields.get("wake_mode") != "hook_only" or not ({"wake_cmd", "wake_driver"} & set(fields)),
                "hook_only cannot configure an external wake driver")
        require("session_check_cmd" not in fields or "wake_cmd" in fields,
                "session_check_cmd requires a command wake driver")
        if driver == "webhook":
            require("wake_url" in fields, "wake_url required for webhook")
        if driver == "command" or (fields.get("wake_mode") in ("observed_wake", "external_queue")
                                   and not driver and name not in ("codex", "antigravity", "claude-code")):
            require("wake_cmd" in fields, "wake_cmd required for command wake")


def validate_agents(agents):
    """Validate operator-local [agents.<name>] target/alias definitions."""
    require(isinstance(agents, dict), "agents must be a table")
    seen_names: set[str] = set()
    for name, spec in agents.items():
        require(isinstance(name, str) and NAME.fullmatch(name), f"invalid agent name: {name!r}")
        require(name not in seen_names, f"duplicate agent name or alias: {name}")
        seen_names.add(name)
        require(isinstance(spec, dict), f"agents.{name} must be a table")
        require(not (set(spec) - _AGENT_FIELDS), f"agents.{name}: unknown fields {set(spec) - _AGENT_FIELDS}")
        harness = spec.get("harness")
        model = spec.get("model")
        require(harness is not None or model is not None, f"agents.{name}: set at least harness or model")
        if harness is not None:
            require(isinstance(harness, str) and NAME.fullmatch(harness.strip().casefold()), f"agents.{name}: invalid harness")
        if model is not None:
            require(isinstance(model, str) and model.strip() and "\0" not in model and "\n" not in model,
                    f"agents.{name}: invalid model")
        if "effort" in spec:
            require(isinstance(spec["effort"], str) and spec["effort"].strip().casefold() in EFFORTS,
                    f"agents.{name}: invalid effort")
        if "aliases" in spec:
            aliases = spec["aliases"]
            require(isinstance(aliases, list) and all(isinstance(a, str) and NAME.fullmatch(a) for a in aliases),
                    f"agents.{name}: invalid aliases")
            for alias in aliases:
                require(alias not in seen_names, f"duplicate agent alias {alias}")
                seen_names.add(alias)
        if "fallback" in spec:
            fallbacks = spec["fallback"]
            require(
                isinstance(fallbacks, list)
                and all(isinstance(f, str) and f.strip() and "\0" not in f and "\n" not in f for f in fallbacks),
                f"agents.{name}: invalid fallback",
            )
        if "timeout_sec" in spec:
            val = spec["timeout_sec"]
            require(type(val) in (int, float) and math.isfinite(val) and val >= 0, f"agents.{name}: invalid timeout_sec")
        if "idle_timeout_sec" in spec:
            val = spec["idle_timeout_sec"]
            require(type(val) in (int, float) and math.isfinite(val) and val >= 0, f"agents.{name}: invalid idle_timeout_sec")
        if "transport" in spec:
            require(spec["transport"] in ("auto", "protocol", "cli"), f"agents.{name}: invalid transport")
        for key in ("max_tool_calls", "max_tokens", "max_turns"):
            if key in spec:
                val = spec[key]
                require(type(val) is int and val > 0, f"agents.{name}: invalid {key}")
        if "max_budget_usd" in spec:
            val = spec["max_budget_usd"]
            require(type(val) in (int, float) and math.isfinite(val) and val > 0, f"agents.{name}: invalid max_budget_usd")
        if "max_permission" in spec:
            require(spec["max_permission"] in PERMISSIONS, f"agents.{name}: invalid max_permission")
        if "description" in spec:
            require(isinstance(spec["description"], str), f"agents.{name}: description must be text")


def load_local_harness_config():
    """Read operator-owned harnesses, reviewers and agent aliases for this installation."""
    override = os.getenv("DCP_HARNESSES_FILE")
    path = Path(override or "~/.config/dcp/harnesses.toml").expanduser()
    local = {}
    reviewers = {}
    agents = {}
    if override or path.exists():
        try:
            with path.open("rb") as source:
                raw = tomllib.load(source)
        except (OSError, ValueError) as exc:
            raise ValidationError(f"cannot load harness configuration {path}: {exc}") from exc
        require(
            raw.keys() <= {"harnesses", "reviewers", "agents"},
            "expected [harnesses.<name>], [reviewers.<name>] or [agents.<name>] tables",
        )
        local = raw.get("harnesses", {})
        reviewers = raw.get("reviewers", {})
        agents = raw.get("agents", {})
        require(isinstance(reviewers, dict) and all(isinstance(p, dict) for p in reviewers.values()),
                "reviewers must contain reviewer profile tables")
        validate_harnesses(local, machine_local=True)
        validate_agents(agents)
    return local, reviewers, agents


def local_harness_settings():
    """Read operator-owned harnesses and reviewer profiles for this installation."""
    local, reviewers, _ = load_local_harness_config()
    return local, reviewers
