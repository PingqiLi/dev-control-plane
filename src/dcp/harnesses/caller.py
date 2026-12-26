"""Caller permission introspection, direct passthrough and multi-harness target routing."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import re
import tomllib
from typing import Any, Mapping

from ..core.errors import ValidationError
from ..core.harness_policy import EFFORTS, PERMISSIONS
from ..core.reviewer_defaults import DEFAULT_REVIEWER_PROFILES
from .permissions import PERMISSION_LEVELS
from .runtime import read_observed_permission

DEFAULT_MAX_CALL_DEPTH = 2
_SAFE_PROJECT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")

BUILTIN_MODEL_PATTERNS: dict[str, tuple[str, ...]] = {
    "antigravity": ("gemini-4-*", "gemini-3*", "gemini-pro-*", "claude-opus-5*", "claude-sonnet-5*"),
    "codex": ("gpt-6*", "gpt-5*", "o3*", "o4*", "codex*"),
    "claude-code": ("claude-opus-4*", "claude-sonnet-4*", "claude-haiku-4*", "claude-*", "opus", "sonnet", "haiku"),
    "gemini-cli": ("gemini-2.5-*", "gemini-2.0-*"),
}
_DEFAULT_PRIORITY = 100
_BUILTIN_PRIORITIES: dict[str, int] = {
    "antigravity": 10,
    "codex": 20,
    "claude-code": 30,
    "gemini-cli": 40,
}


@dataclass(frozen=True)
class CallerContext:
    harness: str | None
    session_id: str | None
    permission: str
    source: str
    authoritative: bool
    depth: int = 0
    detail: str = ""


@dataclass(frozen=True)
class AgentPermissionGrant:
    requested_permission: str
    caller_permission: str
    caller_source: str
    caller_harness: str | None
    caller_session_id: str | None
    ceiling: str
    ceiling_source: str
    effective_permission: str
    clamped: bool


@dataclass(frozen=True)
class ResolvedTarget:
    harness: str
    model: str
    effort: str
    source: str
    profile_name: str | None = None
    explicit_ceiling: str | None = None
    timeout_sec: float | None = None
    idle_timeout_sec: float | None = None
    transport: str | None = None
    max_tool_calls: int | None = None
    max_tokens: int | None = None
    max_turns: int | None = None
    max_budget_usd: float | None = None
    fallbacks: tuple[str, ...] = ()


def _home_dir(env: Mapping[str, str]) -> Path:
    raw = env.get("HOME")
    return Path(raw).expanduser() if raw else Path.home()


def _parse_depth(env: Mapping[str, str]) -> int:
    raw = str(env.get("DCP_CALL_DEPTH", "")).strip()
    if not raw:
        return 0
    if not raw.isdigit():
        raise ValidationError(f"invalid DCP_CALL_DEPTH: {raw!r}")
    return int(raw)


def _canonical_permission(value: str, *, allow_inherit: bool = False) -> str:
    norm = str(value).strip().casefold()
    if norm == "workspace_write":
        norm = "workspace_dev"
    if allow_inherit and norm == "inherit":
        return "inherit"
    if norm not in PERMISSIONS:
        raise ValidationError(f"invalid permission {value!r}")
    return norm


def _map_codex_sandbox(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get("type") or value.get("mode") or value.get("id")
    if not isinstance(value, str):
        return None
    key = value.strip().lstrip(":").casefold().replace("_", "-")
    if key in ("read-only", "readonly"):
        return "readonly"
    if key in ("workspace-write", "workspace-dev"):
        return "workspace_dev"
    if key in ("danger-full-access", "full-access", "workspace-full"):
        return "workspace_full"
    return None


def _codex_rollout_files(thread: str, env: Mapping[str, str]) -> list[Path]:
    from .codex_coord import is_thread_rollout_name, state_rollout_path

    if not _UUID.fullmatch(thread):
        return []
    thread_l = thread.lower()
    raw_home = env.get("CODEX_HOME")
    codex_home = Path(raw_home).expanduser() if raw_home else _home_dir(env) / ".codex"
    found: list[Path] = []
    seen: set[Path] = set()
    current = state_rollout_path(codex_home, thread_l)
    if current is not None:
        try:
            seen.add(current.resolve())
            found.append(current)
        except OSError:
            pass
    today = datetime.now(timezone.utc).date()
    dates = {today - timedelta(days=offset) for offset in range(-1, 14)}
    if thread_l[14] == "7":
        try:
            millis = int(thread_l[:8] + thread_l[9:13], 16)
            origin = datetime.fromtimestamp(millis / 1000, timezone.utc).date()
            dates.update(origin + timedelta(days=d) for d in (-1, 0, 1))
        except (ValueError, OverflowError, OSError):
            pass
    dirs = [codex_home / "sessions" / d.strftime("%Y/%m/%d") for d in sorted(dates, reverse=True)]
    dirs.append(codex_home / "archived_sessions")
    for directory in dirs:
        matches: list[tuple[float, Path]] = []
        try:
            with os.scandir(directory) as entries:
                for idx, entry in enumerate(entries):
                    if idx >= 4096:
                        break
                    if is_thread_rollout_name(entry.name, thread_l) and entry.is_file(follow_symlinks=False):
                        try:
                            mtime = entry.stat().st_mtime
                        except OSError:
                            continue
                        matches.append((mtime, Path(entry.path)))
        except OSError:
            continue
        matches.sort(key=lambda item: item[0], reverse=True)
        for _, path in matches:
            try:
                resolved = path.resolve()
            except OSError:
                continue
            if resolved not in seen:
                seen.add(resolved)
                found.append(path)
    return found


def _extract_codex_turn_context(path: Path) -> tuple[str, str] | None:
    """Scan backward up to 32 MiB (then head 512 KiB) for the newest Codex turn_context."""
    try:
        size = path.stat().st_size
    except OSError:
        return None

    def scan_lines(lines: list[bytes]) -> tuple[str, str] | None:
        for raw in reversed(lines):
            if b"turn_context" not in raw:
                continue
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(obj, dict) or obj.get("type") != "turn_context":
                continue
            payload = obj.get("payload")
            if not isinstance(payload, dict):
                continue
            for field in ("sandbox_policy", "active_permission_profile"):
                mapped = _map_codex_sandbox(payload.get(field))
                if mapped:
                    raw_val = payload.get(field)
                    tag = raw_val.get("type") or raw_val.get("id") if isinstance(raw_val, dict) else str(raw_val)
                    return mapped, f"{field}={tag}"
        return None

    try:
        with path.open("rb") as stream:
            window = min(size, 32 * 1024 * 1024)
            step = 1024 * 1024
            pos = size
            scanned = 0
            carry = b""
            while pos > 0 and scanned < window:
                read_len = min(step, pos, window - scanned)
                pos -= read_len
                stream.seek(pos)
                data = stream.read(read_len) + carry
                if pos > 0:
                    nl = data.find(b"\n")
                    if nl >= 0:
                        carry = data[:nl]
                        data = data[nl + 1:]
                    else:
                        carry = data if len(data) <= 2 * 1024 * 1024 else b""
                        scanned += read_len
                        continue
                else:
                    carry = b""
                if b"turn_context" in data:
                    hit = scan_lines(data.splitlines())
                    if hit:
                        return hit
                scanned += read_len
            if pos > 0:
                stream.seek(0)
                head = stream.read(512 * 1024)
                if b"turn_context" in head:
                    hit = scan_lines(head.splitlines())
                    if hit:
                        return hit
    except OSError:
        return None
    return None


def _detect_codex_permission(session_id: str | None, env: Mapping[str, str]) -> tuple[str, str, bool, str]:
    if session_id:
        for path in _codex_rollout_files(session_id, env):
            hit = _extract_codex_turn_context(path)
            if hit:
                return hit[0], "codex_turn_context", True, hit[1]
    raw_home = env.get("CODEX_HOME")
    codex_home = Path(raw_home).expanduser() if raw_home else _home_dir(env) / ".codex"
    cfg_path = codex_home / "config.toml"
    if cfg_path.is_file():
        try:
            cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cfg = {}
        mapped = _map_codex_sandbox(cfg.get("sandbox_mode"))
        if mapped:
            return mapped, "codex_config", True, f"sandbox_mode={cfg.get('sandbox_mode')}"
    return "workspace_dev", "codex_default_dev", False, "default"


def _map_antigravity_settings(settings: Mapping[str, Any]) -> tuple[str, str] | None:
    preset = settings.get("permissionPreset")
    if isinstance(preset, str) and preset.strip():
        upper = preset.strip().upper()
        if "TURBO" in upper or "ALWAYS_PROCEED" in upper:
            return "workspace_full", f"permissionPreset={preset}"
        if "PLAN" in upper or "READONLY" in upper or "READ_ONLY" in upper:
            return "readonly", f"permissionPreset={preset}"
        if any(tok in upper for tok in ("AUTO", "REQUEST_REVIEW", "DEFAULT", "ACCEPT_EDITS")):
            return "workspace_dev", f"permissionPreset={preset}"
    policy = settings.get("autoExecutionPolicy")
    if isinstance(policy, str) and policy.strip():
        upper = policy.strip().upper()
        if "EAGER" in upper and settings.get("enableTerminalSandbox") is False:
            return "workspace_full", f"autoExecutionPolicy={policy}"
        if "OFF" in upper or "AUTO" in upper or "EAGER" in upper:
            return "workspace_dev", f"autoExecutionPolicy={policy}"
    return None


def _map_agy_cli_settings(settings: Mapping[str, Any]) -> tuple[str, str] | None:
    tool_perm = str(settings.get("toolPermission") or "").strip().casefold()
    agent_mode = str(settings.get("agentMode") or "").strip().casefold()
    if tool_perm == "always-proceed":
        return "workspace_full", "toolPermission=always-proceed"
    if agent_mode == "plan":
        return "readonly", "agentMode=plan"
    if agent_mode in ("auto", "accept-edits", "default"):
        return "workspace_dev", f"agentMode={agent_mode}"
    if tool_perm in ("request-review", "strict"):
        return "workspace_dev", f"toolPermission={tool_perm}"
    return None


def _read_json_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _detect_antigravity_permission(env: Mapping[str, str]) -> tuple[str, str, bool, str]:
    gemini_dir = _home_dir(env) / ".gemini"
    app_data = env.get("ANTIGRAVITY_APP_DATA_DIR", "")
    is_cli = app_data.rstrip("/\\").endswith("antigravity-cli")
    is_desktop = bool(
        not is_cli
        and (env.get("ANTIGRAVITY_PROJECT_ID") or env.get("ANTIGRAVITY_LS_ADDRESS") or env.get("ANTIGRAVITY_AGENT"))
    )
    if is_desktop:
        project_id = str(env.get("ANTIGRAVITY_PROJECT_ID") or "").strip()
        if project_id and _SAFE_PROJECT_ID.fullmatch(project_id):
            proj_data = _read_json_file(gemini_dir / "config/projects" / f"{project_id}.json")
            proj_settings = proj_data.get("settings") if isinstance(proj_data, dict) else None
            if isinstance(proj_settings, dict):
                mapped = _map_antigravity_settings(proj_settings)
                if mapped:
                    return mapped[0], "antigravity_project_config", True, mapped[1]
        global_cfg = _read_json_file(gemini_dir / "config/config.json")
        user_settings = global_cfg.get("userSettings") if isinstance(global_cfg, dict) else None
        if isinstance(user_settings, dict):
            mapped = _map_antigravity_settings(user_settings)
            if mapped:
                return mapped[0], "antigravity_global_config", True, mapped[1]
    cli_cfg = _read_json_file(gemini_dir / "antigravity-cli/settings.json")
    if cli_cfg:
        mapped = _map_agy_cli_settings(cli_cfg)
        if mapped:
            return mapped[0], "antigravity_cli_settings", True, mapped[1]
    if not is_desktop:
        global_cfg = _read_json_file(gemini_dir / "config/config.json")
        user_settings = global_cfg.get("userSettings") if isinstance(global_cfg, dict) else None
        if isinstance(user_settings, dict):
            mapped = _map_antigravity_settings(user_settings)
            if mapped:
                return mapped[0], "antigravity_global_config", True, mapped[1]
    return "workspace_dev", "antigravity_default_auto", False, "default_auto"


def _map_claude_mode(mode: Any) -> str | None:
    if not isinstance(mode, str):
        return None
    key = mode.strip()
    if key == "plan":
        return "readonly"
    if key == "bypassPermissions":
        return "workspace_full"
    if key in ("default", "acceptEdits", "auto", "dontAsk"):
        return "workspace_dev"
    return None


def _detect_claude_permission(session_id: str | None, env: Mapping[str, str]) -> tuple[str, str, bool, str]:
    home = _home_dir(env)
    if session_id:
        cached = read_observed_permission("claude-code", session_id, home=home)
        if cached:
            mapped = _map_claude_mode(cached.get("permission_mode"))
            if mapped:
                return mapped, "claude_hook_cache", True, f"permission_mode={cached['permission_mode']}"
    raw_dir = env.get("CLAUDE_CONFIG_DIR")
    claude_dir = Path(raw_dir).expanduser() if raw_dir else home / ".claude"
    cfg = _read_json_file(claude_dir / "settings.json")
    perms = cfg.get("permissions") if isinstance(cfg, dict) else None
    if isinstance(perms, dict):
        mapped = _map_claude_mode(perms.get("defaultMode"))
        if mapped:
            return mapped, "claude_settings", True, f"defaultMode={perms['defaultMode']}"
    return "workspace_dev", "claude_default_dev", False, "default"


def _detect_for_host(harness: str, session_id: str | None, env: Mapping[str, str]) -> tuple[str, str, bool, str]:
    if harness == "codex":
        return _detect_codex_permission(session_id, env)
    if harness == "antigravity":
        return _detect_antigravity_permission(env)
    if harness == "claude-code":
        return _detect_claude_permission(session_id, env)
    return "workspace_dev", f"{harness}_default_dev", False, "default"


def detect_caller_context(
    env: Mapping[str, str] | None = None,
    *,
    registry=None,
) -> CallerContext:
    """Inspect the active parent session and resolve its permission tier without calling any model."""
    src_env = os.environ if env is None else env
    depth = _parse_depth(src_env)
    from .registry import default_harness_registry

    reg = registry if registry is not None else default_harness_registry()
    explicit_harness = (src_env.get("DCP_HARNESS") or "").strip()
    matches: list[tuple[str, str | None]] = []
    if explicit_harness:
        host = reg.for_identity(explicit_harness)
        matches.append((host.name, host.identity.resolve_session_from_env(src_env)))
    else:
        for name in reg.list_harnesses():
            host = reg.resolve(name)
            detected = host.identity.resolve_session_from_env(src_env)
            if detected:
                matches.append((host.name, detected))

    if not matches:
        harness, session_id = None, None
        permission, source, authoritative, detail = "workspace_dev", "human_default_dev", False, "default"
    elif len(matches) == 1:
        harness, session_id = matches[0]
        permission, source, authoritative, detail = _detect_for_host(harness, session_id, src_env)
    else:
        # Fail-safe across ambiguous nested shells: take the most restrictive observed tier.
        observations = [(*pair, *_detect_for_host(pair[0], pair[1], src_env)) for pair in matches]
        chosen = min(observations, key=lambda item: (PERMISSION_LEVELS[item[2]], not item[4], item[0]))
        harness, session_id, permission, _, authoritative, detail = chosen
        source = "multiple_sessions_min"
        detail = f"min_across={','.join(p[0] for p in matches)}; {detail}"

    nested_raw = str(src_env.get("DCP_CALLER_PERMISSION") or "").strip()
    if nested_raw:
        try:
            nested = _canonical_permission(nested_raw)
        except ValidationError:
            nested = "readonly"  # Fail closed on corrupted attenuation env.
        if PERMISSION_LEVELS[nested] < PERMISSION_LEVELS[permission]:
            permission = nested
            source = f"{source}+nested_attenuated"
            authoritative = True
            detail = f"{detail}; attenuated_by=DCP_CALLER_PERMISSION:{nested}".lstrip("; ")
        elif not authoritative and PERMISSION_LEVELS[nested] == PERMISSION_LEVELS[permission]:
            source = f"{source}+nested_attenuated"
            authoritative = True
            detail = f"{detail}; attenuated_by=DCP_CALLER_PERMISSION:{nested}".lstrip("; ")

    return CallerContext(
        harness=harness,
        session_id=session_id,
        permission=permission,
        source=source,
        authoritative=authoritative,
        depth=depth,
        detail=detail,
    )


def resolve_agent_permission(
    requested: str,
    *,
    caller: CallerContext,
    explicit_ceiling: str | None = None,
    clamp: bool = False,
    harness: str = "harness",
    max_depth: int = DEFAULT_MAX_CALL_DEPTH,
) -> AgentPermissionGrant:
    """Resolve child permission with direct caller passthrough, anti-escalation and explicit ceiling caps."""
    if max_depth < 1:
        raise ValidationError("max_depth must be positive")
    if caller.depth >= max_depth:
        raise ValidationError(
            f"nested agent call depth {caller.depth} reached limit {max_depth} "
            "(refusing recursive subagent launch)"
        )
    req = _canonical_permission(requested, allow_inherit=True)
    if explicit_ceiling is not None and explicit_ceiling not in PERMISSIONS:
        raise ValidationError(f"{harness}: invalid max_permission ceiling {explicit_ceiling!r}")

    desired = caller.permission if req == "inherit" else req
    clamped = False

    # Prevent a lower-privilege parent session from escalating a child agent.
    if (
        req != "inherit"
        and caller.authoritative
        and PERMISSION_LEVELS[desired] > PERMISSION_LEVELS[caller.permission]
    ):
        if not clamp:
            raise ValidationError(
                f"{harness}: requested permission {desired} exceeds caller permission "
                f"{caller.permission} ({caller.source})"
            )
        desired = caller.permission
        clamped = True

    if explicit_ceiling is not None:
        ceiling = explicit_ceiling
        ceiling_source = "explicit_config"
        if PERMISSION_LEVELS[desired] > PERMISSION_LEVELS[explicit_ceiling]:
            if req == "inherit" or clamp:
                effective = explicit_ceiling
                clamped = True
            else:
                raise ValidationError(
                    f"{harness}: requested permission {desired} exceeds max_permission ceiling {explicit_ceiling}"
                )
        else:
            effective = desired
        if caller.authoritative and PERMISSION_LEVELS[caller.permission] < PERMISSION_LEVELS[ceiling]:
            ceiling = caller.permission
            ceiling_source = f"caller:{caller.source}"
    else:
        effective = desired
        if caller.authoritative:
            ceiling = caller.permission
            ceiling_source = f"caller:{caller.source}"
        else:
            ceiling = "workspace_full"
            ceiling_source = "direct_passthrough"

    return AgentPermissionGrant(
        requested_permission=req,
        caller_permission=caller.permission,
        caller_source=caller.source,
        caller_harness=caller.harness,
        caller_session_id=caller.session_id,
        ceiling=ceiling,
        ceiling_source=ceiling_source,
        effective_permission=effective,
        clamped=clamped,
    )


def _pattern_specificity(pattern: str) -> tuple[int, int]:
    """Rank exact matches above longer literal prefixes above broad wildcards."""
    p = pattern.casefold()
    has_glob = any(ch in p for ch in "*?[")
    literal_len = len(p.replace("*", "").replace("?", ""))
    return (0 if has_glob else 1, literal_len)


def _match_model_patterns(model: str, patterns: tuple[str, ...]) -> tuple[int, int] | None:
    best: tuple[int, int] | None = None
    model_cf = model.casefold()
    for pat in patterns:
        if fnmatchcase(model_cf, pat.casefold()):
            score = _pattern_specificity(pat)
            if best is None or score > best:
                best = score
    return best


def _lookup_named_profile(registry, key: str) -> tuple[str, dict[str, Any], str] | None:
    norm = key.strip().casefold()
    for name, spec in getattr(registry, "local_agents", {}).items():
        aliases = [a.casefold() for a in spec.get("aliases", ())]
        if name.casefold() == norm or norm in aliases:
            return name, spec, "local_agent"
    for name, spec in getattr(registry, "local_reviewers", {}).items():
        if name.casefold() == norm:
            return name, spec, "local_reviewer"
    for name, spec in DEFAULT_REVIEWER_PROFILES.items():
        if name.casefold() == norm:
            return name, spec, "default_profile"
    return None


def _parse_effort(effort: str | None) -> str:
    if effort is None:
        return ""
    norm = effort.strip().casefold()
    if norm and norm not in EFFORTS:
        raise ValidationError(f"invalid --effort {effort!r}; choose from {', '.join(EFFORTS)}")
    return norm


def _min_ceiling(a: str | None, b: str | None) -> str | None:
    if a is None:
        return b
    if b is None:
        return a
    return a if PERMISSION_LEVELS[a] <= PERMISSION_LEVELS[b] else b


def _parse_target_spec(raw: str) -> tuple[str | None, str, str]:
    """Parse `<harness>:<model>[@<effort>]`."""
    harness_part, _, rest = raw.partition(":")
    model_part, sep, effort_part = rest.rpartition("@")
    if sep and effort_part.strip().casefold() in EFFORTS:
        model_str = model_part.strip()
        effort_str = _parse_effort(effort_part)
    else:
        model_str = rest.strip()
        effort_str = ""
    return harness_part.strip() or None, model_str, effort_str


def _resolve_harness_for_model(registry, model: str) -> tuple[str, str]:
    # 1. Exact model match in [agents.*]
    agent_hits = [
        (name, spec)
        for name, spec in getattr(registry, "local_agents", {}).items()
        if str(spec.get("model") or "").casefold() == model.casefold() and spec.get("harness")
    ]
    if len(agent_hits) == 1:
        host = registry.resolve(agent_hits[0][1]["harness"])
        return host.name, f"local_agent:{agent_hits[0][0]}"

    # 2. Match explicit harnesses.<name>.models, then built-in patterns.
    explicit_models: dict[str, tuple[str, ...]] = getattr(registry, "harness_models", {})
    priorities: dict[str, int] = getattr(registry, "harness_priorities", {})
    candidates: list[tuple[tuple[int, int, int, int], str, str]] = []
    seen: set[str] = set()
    all_names = list(dict.fromkeys((*registry.list_harnesses(), *BUILTIN_MODEL_PATTERNS)))
    for name in all_names:
        if not registry.has(name):
            continue
        host = registry.resolve(name)
        if host.name in seen:
            continue
        seen.add(host.name)
        exp = explicit_models.get(host.name, ())
        score = _match_model_patterns(model, exp) if exp else None
        if score is not None:
            prio = priorities.get(host.name, _BUILTIN_PRIORITIES.get(host.name, _DEFAULT_PRIORITY))
            candidates.append(((1, score[0], score[1], -prio), host.name, "configured_models"))
            continue
        default_model = getattr(host.headless_run, "model", "")
        if default_model and default_model.casefold() == model.casefold():
            prio = priorities.get(host.name, _BUILTIN_PRIORITIES.get(host.name, _DEFAULT_PRIORITY))
            candidates.append(((1, 1, len(default_model), -prio), host.name, "harness_default_model"))
            continue
        builtin = BUILTIN_MODEL_PATTERNS.get(host.name, ())
        score = _match_model_patterns(model, builtin) if builtin else None
        if score is not None:
            prio = priorities.get(host.name, _BUILTIN_PRIORITIES.get(host.name, _DEFAULT_PRIORITY))
            candidates.append(((0, score[0], score[1], -prio), host.name, "builtin_model_pattern"))

    if not candidates:
        raise ValidationError(
            f"cannot infer harness for model {model!r}; specify --harness <name> or configure models in harnesses.toml"
        )
    candidates.sort(key=lambda item: item[0], reverse=True)
    top_score = candidates[0][0]
    tied = [c for c in candidates if c[0] == top_score]
    if len(tied) > 1:
        # Prefer healthy authenticated harness if unambiguously one is healthy.
        healthy = []
        for entry in tied:
            try:
                report = registry.resolve(entry[1]).diagnose()
                if report.get("auth", {}).get("status") == "healthy":
                    healthy.append(entry)
            except Exception:
                continue
        if len(healthy) == 1:
            return healthy[0][1], f"{healthy[0][2]}+healthy"
        names = ", ".join(sorted(c[1] for c in tied))
        raise ValidationError(
            f"model {model!r} matches multiple harnesses ({names}); specify --harness or --target <harness>:<model>"
        )
    return candidates[0][1], candidates[0][2]


def resolve_agent_target(
    registry,
    *,
    target: str | None = None,
    harness: str | None = None,
    model: str | None = None,
    effort: str | None = None,
) -> ResolvedTarget:
    """Resolve (--target / --harness / --model / --effort) into a concrete registered harness invocation target."""
    req_effort = _parse_effort(effort)
    resolved_harness = harness.strip() if isinstance(harness, str) and harness.strip() else None
    resolved_model = model.strip() if isinstance(model, str) and model.strip() else ""
    resolved_effort = req_effort
    profile_name: str | None = None
    profile_ceiling: str | None = None
    timeout_sec: float | None = None
    idle_timeout_sec: float | None = None
    transport: str | None = None
    max_tool_calls: int | None = None
    max_tokens: int | None = None
    max_turns: int | None = None
    max_budget_usd: float | None = None
    fallbacks: tuple[str, ...] = ()
    source = "explicit"

    def _apply_spec_extras(spec: dict[str, Any]) -> None:
        nonlocal profile_ceiling, timeout_sec, idle_timeout_sec, transport
        nonlocal max_tool_calls, max_tokens, max_turns, max_budget_usd, fallbacks
        profile_ceiling = spec.get("max_permission")
        timeout_sec = spec.get("timeout_sec")
        idle_timeout_sec = spec.get("idle_timeout_sec")
        transport = spec.get("transport")
        max_tool_calls = spec.get("max_tool_calls")
        max_tokens = spec.get("max_tokens")
        max_turns = spec.get("max_turns")
        max_budget_usd = spec.get("max_budget_usd")
        fallbacks = tuple(spec.get("fallback") or ())

    if target and target.strip():
        raw_target = target.strip()
        named = _lookup_named_profile(registry, raw_target)
        if named is not None:
            profile_name, spec, source = named
            if resolved_harness is None:
                resolved_harness = str(spec.get("harness") or spec.get("cli") or "").strip() or None
            if not resolved_model:
                resolved_model = str(spec.get("model") or "").strip()
            if not resolved_effort:
                resolved_effort = _parse_effort(spec.get("effort"))
            _apply_spec_extras(spec)
        elif ":" in raw_target:
            t_harness, t_model, t_effort = _parse_target_spec(raw_target)
            if resolved_harness is None:
                resolved_harness = t_harness
            if not resolved_model:
                resolved_model = t_model
            if not resolved_effort:
                resolved_effort = t_effort
            source = "target_spec"
        elif registry.has(raw_target) and resolved_harness is None:
            resolved_harness = raw_target
            source = "harness_target"
        elif not resolved_model:
            resolved_model = raw_target
            source = "model_target"

    if resolved_harness is None:
        if not resolved_model:
            raise ValidationError("specify --model, --harness, or --target")
        # Also allow --model <agent_alias> shorthand when unambiguously matching an agent alias.
        named = _lookup_named_profile(registry, resolved_model)
        if named is not None and named[2] == "local_agent":
            profile_name, spec, source = named
            resolved_harness = str(spec.get("harness") or "").strip() or None
            resolved_model = str(spec.get("model") or "").strip()
            if not resolved_effort:
                resolved_effort = _parse_effort(spec.get("effort"))
            _apply_spec_extras(spec)
        if resolved_harness is None:
            resolved_harness, inferred_src = _resolve_harness_for_model(registry, resolved_model)
            source = inferred_src if source == "explicit" else f"{source}+{inferred_src}"

    try:
        host = registry.resolve(resolved_harness)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc

    explicit_ceilings: dict[str, str] = getattr(registry, "explicit_ceilings", {})
    harness_ceiling = explicit_ceilings.get(host.name)
    combined_ceiling = _min_ceiling(harness_ceiling, profile_ceiling)
    if timeout_sec is None:
        timeout_sec = getattr(registry, "harness_timeouts", {}).get(host.name)
    if idle_timeout_sec is None:
        idle_timeout_sec = getattr(registry, "harness_idle_timeouts", {}).get(host.name)
    if transport is None:
        transport = getattr(registry, "harness_transports", {}).get(host.name)

    return ResolvedTarget(
        harness=host.name,
        model=resolved_model or getattr(host.headless_run, "model", ""),
        effort=resolved_effort,
        source=source,
        profile_name=profile_name,
        explicit_ceiling=combined_ceiling,
        timeout_sec=timeout_sec,
        idle_timeout_sec=idle_timeout_sec,
        transport=transport,
        max_tool_calls=max_tool_calls,
        max_tokens=max_tokens,
        max_turns=max_turns,
        max_budget_usd=max_budget_usd,
        fallbacks=fallbacks,
    )
