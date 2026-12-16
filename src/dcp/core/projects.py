"""Project registration and declarative configuration management.

Core treats every registered project identically through its ProjectSpec and
explicitly selected plugin adapter name. No project ID has hardcoded privileges.
"""

from __future__ import annotations

import math
import re
import sqlite3
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .db import PATH_OBSERVATIONS, StateDB
from .engine import OperationEngine
from .errors import ConflictError, NotFoundError, ValidationError
from .policy import validate_policy
from .schedules import ScheduleStore
from .resources import validate_resources_config
from .schema import (
    canonical_text,
    check_branch_name,
    check_env_name,
    check_exact_keys,
    check_repo_slug,
    check_slug,
    check_text,
    load_config_file,
    loads_strict_json,
    require,
)

PROVIDERS = frozenset({"github", "local"})


def validate_patrol_config(raw: Any) -> dict[str, Any]:
    obj = check_exact_keys(
        raw, required=set(), optional={"enabled", "interval_seconds", "stale_acceptance_seconds", "debounce_seconds"},
        label="config.patrol (AI analysis and proposals are configured under [compound])",
    )
    for key, value in obj.items():
        if key == "enabled":
            require(type(value) is bool, "config.patrol.enabled must be a boolean")
        else:
            minimum = {"debounce_seconds": 0, "interval_seconds": 5}.get(key, 1)
            require(type(value) is int and minimum <= value <= 31536000,
                    f"config.patrol.{key} must be an integer between {minimum} and 31536000")
    return dict(obj)


def is_patrol_enabled(config: dict[str, Any] | None) -> bool:
    """Return True only when the project explicitly enables Flow Patrol (`config.patrol.enabled == True`)."""
    if not isinstance(config, dict):
        return False
    patrol = config.get("patrol")
    return isinstance(patrol, dict) and patrol.get("enabled") is True


OPERATOR_NOTIFY_TRANSPORTS: tuple[str, ...] = ("pull_relay",)
OPERATOR_NOTIFY_EVENTS: tuple[str, ...] = (
    "task_escalated",
    "goal_critical_path_blocked",
    "uncertain_operation",
    "manual_acceptance",
)
OPERATOR_NOTIFY_DEFAULT_EVENTS: tuple[str, ...] = (
    "task_escalated",
    "goal_critical_path_blocked",
    "uncertain_operation",
)
OPERATOR_NOTIFY_DEFAULT_COOLDOWN_SECONDS = 1800
OPERATOR_NOTIFY_DEFAULT_MAX_PER_24H = 12
OPERATOR_NOTIFY_MAX_PER_24H_CEILING = 80
_FORBIDDEN_SECRET_KEYS = frozenset({"token", "secret", "api_key", "password", "bearer_token"})


def _validate_http_base_url(raw: Any, label: str) -> str:
    txt = check_text(raw, label, max_len=256, allow_whitespace=False)
    parsed = urlsplit(txt)
    require(
        parsed.scheme in ("http", "https") and bool(parsed.netloc),
        f"{label} must be a valid http(s) URL",
    )
    require(
        parsed.username is None and parsed.password is None and not parsed.query and not parsed.fragment,
        f"{label} must not embed credentials, query, or fragment",
    )
    return txt.rstrip("/")


def validate_operator_notify_config(raw: Any) -> dict[str, Any]:
    """Validate and normalize declarative project-agnostic `config["operator_notify"]` policy."""
    require(isinstance(raw, dict), "config.operator_notify must be a mapping")
    forbidden_top = sorted(_FORBIDDEN_SECRET_KEYS & set(raw.keys()))
    require(
        not forbidden_top,
        f"config.operator_notify must reference secrets via token_env, not plaintext keys: {forbidden_top}",
    )
    obj = check_exact_keys(
        raw,
        required=set(),
        optional={
            "enabled",
            "transport",
            "events",
            "cooldown_seconds",
            "max_per_24h",
            "quiet_hours",
            "timezone_offset_hours",
            "taskboard_base_url",
            "relay_stale_seconds",
        },
        label="config.operator_notify (pull_relay)",
    )
    out: dict[str, Any] = {}
    if "enabled" in obj:
        require(type(obj["enabled"]) is bool, "config.operator_notify.enabled must be a boolean")
        out["enabled"] = obj["enabled"]
    if "transport" in obj:
        tr = check_text(obj["transport"], "config.operator_notify.transport", allow_whitespace=False)
        require(
            tr in OPERATOR_NOTIFY_TRANSPORTS,
            f"config.operator_notify.transport must be one of: {', '.join(OPERATOR_NOTIFY_TRANSPORTS)}",
        )
        out["transport"] = tr
    if "events" in obj:
        ev = obj["events"]
        require(isinstance(ev, list) and len(ev) <= len(OPERATOR_NOTIFY_EVENTS), "config.operator_notify.events must be a list")
        norm_ev: list[str] = []
        for idx, item in enumerate(ev):
            val = check_text(item, f"config.operator_notify.events[{idx}]", allow_whitespace=False)
            require(
                val in OPERATOR_NOTIFY_EVENTS,
                f"config.operator_notify.events[{idx}] unsupported event '{val}'; choose from: {', '.join(OPERATOR_NOTIFY_EVENTS)}",
            )
            if val not in norm_ev:
                norm_ev.append(val)
        out["events"] = norm_ev
    if "cooldown_seconds" in obj:
        cd = obj["cooldown_seconds"]
        require(type(cd) is int and 0 <= cd <= 86400, "config.operator_notify.cooldown_seconds must be an integer 0..86400")
        out["cooldown_seconds"] = cd
    if "max_per_24h" in obj:
        mp = obj["max_per_24h"]
        require(
            type(mp) is int and 1 <= mp <= OPERATOR_NOTIFY_MAX_PER_24H_CEILING,
            f"config.operator_notify.max_per_24h must be an integer 1..{OPERATOR_NOTIFY_MAX_PER_24H_CEILING}",
        )
        out["max_per_24h"] = mp
    if "quiet_hours" in obj and obj["quiet_hours"] is not None:
        qh = obj["quiet_hours"]
        require(
            isinstance(qh, list) and len(qh) == 2 and all(type(x) is int and 0 <= x <= 23 for x in qh),
            "config.operator_notify.quiet_hours must be [start_hour, end_hour] with integers 0..23",
        )
        require(qh[0] != qh[1], "config.operator_notify.quiet_hours start and end hour must differ")
        out["quiet_hours"] = [qh[0], qh[1]]
    if "timezone_offset_hours" in obj:
        tz = obj["timezone_offset_hours"]
        require(
            type(tz) is int and -12 <= tz <= 14,
            "config.operator_notify.timezone_offset_hours must be an integer -12..14",
        )
        out["timezone_offset_hours"] = tz
    if "taskboard_base_url" in obj and obj["taskboard_base_url"] is not None:
        out["taskboard_base_url"] = _validate_http_base_url(
            obj["taskboard_base_url"], "config.operator_notify.taskboard_base_url"
        )
    if "relay_stale_seconds" in obj:
        rs = obj["relay_stale_seconds"]
        require(
            type(rs) is int and 30 <= rs <= 86400,
            "config.operator_notify.relay_stale_seconds must be an integer 30..86400",
        )
        out["relay_stale_seconds"] = rs
    return out


def resolve_operator_notify_config(config: dict[str, Any] | None) -> dict[str, Any]:
    """Return normalized effective operator_notify settings with safe defaults."""
    raw = config.get("operator_notify") if isinstance(config, dict) else None
    cfg = dict(raw) if isinstance(raw, dict) else {}
    return {
        "enabled": cfg.get("enabled") is True,
        "transport": str(cfg.get("transport") or "pull_relay"),
        "events": list(cfg.get("events") if isinstance(cfg.get("events"), list) else OPERATOR_NOTIFY_DEFAULT_EVENTS),
        "cooldown_seconds": int(cfg.get("cooldown_seconds", OPERATOR_NOTIFY_DEFAULT_COOLDOWN_SECONDS)),
        "max_per_24h": int(cfg.get("max_per_24h", OPERATOR_NOTIFY_DEFAULT_MAX_PER_24H)),
        "quiet_hours": list(cfg["quiet_hours"]) if isinstance(cfg.get("quiet_hours"), list) else None,
        "timezone_offset_hours": int(cfg.get("timezone_offset_hours", 0)),
        "taskboard_base_url": str(cfg["taskboard_base_url"]).rstrip("/") if cfg.get("taskboard_base_url") else None,
        "relay_stale_seconds": int(cfg.get("relay_stale_seconds", 600)),
    }


def is_operator_notify_enabled(config: dict[str, Any] | None) -> bool:
    """Return True only when `config.operator_notify.enabled == True`."""
    return resolve_operator_notify_config(config)["enabled"]


GIT_BACKUP_DEFAULT_INTERVAL_SECONDS = 900
GIT_BACKUP_MIN_INTERVAL_SECONDS = 60
GIT_BACKUP_MAX_INTERVAL_SECONDS = 86400
GIT_BACKUP_DEFAULT_RETRY_BACKOFF_SECONDS = 120
GIT_BACKUP_MIN_RETRY_BACKOFF_SECONDS = 10
GIT_BACKUP_MAX_RETRY_BACKOFF_SECONDS = 86400
GIT_BACKUP_DEFAULT_TIMEOUT_SECONDS = 120
GIT_BACKUP_MIN_TIMEOUT_SECONDS = 10
GIT_BACKUP_MAX_TIMEOUT_SECONDS = 600
GIT_BACKUP_DEFAULT_USERNAME = "x-access-token"
_GIT_BACKUP_FORBIDDEN_SECRET_KEYS = _FORBIDDEN_SECRET_KEYS | frozenset({"authorization", "credentials"})
_SCP_GIT_URL_RE = re.compile(r"^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+:[^\s:@][^\s]*$")


def _validate_git_remote_url(raw: Any, label: str) -> str:
    txt = check_text(raw, label, max_len=512, allow_whitespace=False)
    require(not txt.startswith("-"), f"{label} must not start with '-'")
    require(all(ord(ch) >= 0x20 and ord(ch) != 0x7F for ch in txt), f"{label} contains control characters")
    if "://" in txt:
        parsed = urlsplit(txt)
        if parsed.scheme in ("https", "http"):
            require(bool(parsed.hostname), f"{label} must include a valid host")
            require(
                parsed.username is None and parsed.password is None and not parsed.query and not parsed.fragment,
                f"{label} must not embed credentials, query, or fragment; use token_env instead",
            )
            return txt
        if parsed.scheme == "ssh":
            require(bool(parsed.hostname), f"{label} must include a valid host")
            require(
                parsed.password is None and not parsed.query and not parsed.fragment,
                f"{label} must not embed passwords, query, or fragment",
            )
            return txt
        if parsed.scheme == "file":
            require(bool(parsed.path) and parsed.path.startswith("/"), f"{label} file:// URL must use an absolute path")
            return txt
        raise ValidationError(f"{label} uses unsupported scheme '{parsed.scheme}'")
    if _SCP_GIT_URL_RE.match(txt):
        return txt
    if txt.startswith("/"):
        return txt
    raise ValidationError(
        f"{label} must be an https://, ssh://, git@host:path, file://, or absolute local path"
    )


def validate_git_backup_config(raw: Any) -> dict[str, Any]:
    """Validate and normalize declarative project-agnostic `config["git_backup"]` policy."""
    require(isinstance(raw, dict), "config.git_backup must be a mapping")
    forbidden = sorted(_GIT_BACKUP_FORBIDDEN_SECRET_KEYS & set(raw.keys()))
    require(
        not forbidden,
        f"config.git_backup must reference credentials via token_env, not plaintext keys: {forbidden}",
    )
    obj = check_exact_keys(
        raw,
        required=set(),
        optional={
            "enabled",
            "remote_url",
            "branch",
            "remote_branch",
            "token_env",
            "username",
            "push_on_land",
            "interval_seconds",
            "retry_backoff_seconds",
            "timeout_seconds",
        },
        label="config.git_backup",
    )
    out: dict[str, Any] = {}
    if "enabled" in obj:
        require(type(obj["enabled"]) is bool, "config.git_backup.enabled must be a boolean")
        out["enabled"] = obj["enabled"]
    if "push_on_land" in obj:
        require(type(obj["push_on_land"]) is bool, "config.git_backup.push_on_land must be a boolean")
        out["push_on_land"] = obj["push_on_land"]
    if "remote_url" in obj and obj["remote_url"] is not None:
        out["remote_url"] = _validate_git_remote_url(obj["remote_url"], "config.git_backup.remote_url")
    if "branch" in obj and obj["branch"] is not None:
        out["branch"] = check_branch_name(obj["branch"], "config.git_backup.branch")
    if "remote_branch" in obj and obj["remote_branch"] is not None:
        out["remote_branch"] = check_branch_name(obj["remote_branch"], "config.git_backup.remote_branch")
    if "token_env" in obj and obj["token_env"] is not None:
        out["token_env"] = check_env_name(obj["token_env"], "config.git_backup.token_env")
    if "username" in obj and obj["username"] is not None:
        uname = check_text(obj["username"], "config.git_backup.username", max_len=128, allow_whitespace=False)
        require(
            ":" not in uname and "@" not in uname,
            "config.git_backup.username must not contain ':' or '@'",
        )
        out["username"] = uname
    if "interval_seconds" in obj:
        iv = obj["interval_seconds"]
        require(
            type(iv) is int and (iv == 0 or GIT_BACKUP_MIN_INTERVAL_SECONDS <= iv <= GIT_BACKUP_MAX_INTERVAL_SECONDS),
            f"config.git_backup.interval_seconds must be 0 or an integer between "
            f"{GIT_BACKUP_MIN_INTERVAL_SECONDS} and {GIT_BACKUP_MAX_INTERVAL_SECONDS}",
        )
        out["interval_seconds"] = iv
    if "retry_backoff_seconds" in obj:
        rb = obj["retry_backoff_seconds"]
        require(
            type(rb) is int
            and GIT_BACKUP_MIN_RETRY_BACKOFF_SECONDS <= rb <= GIT_BACKUP_MAX_RETRY_BACKOFF_SECONDS,
            f"config.git_backup.retry_backoff_seconds must be an integer between "
            f"{GIT_BACKUP_MIN_RETRY_BACKOFF_SECONDS} and {GIT_BACKUP_MAX_RETRY_BACKOFF_SECONDS}",
        )
        out["retry_backoff_seconds"] = rb
    if "timeout_seconds" in obj:
        to = obj["timeout_seconds"]
        require(
            type(to) is int and GIT_BACKUP_MIN_TIMEOUT_SECONDS <= to <= GIT_BACKUP_MAX_TIMEOUT_SECONDS,
            f"config.git_backup.timeout_seconds must be an integer between "
            f"{GIT_BACKUP_MIN_TIMEOUT_SECONDS} and {GIT_BACKUP_MAX_TIMEOUT_SECONDS}",
        )
        out["timeout_seconds"] = to
    return out


def resolve_git_backup_config(spec_or_config: ProjectSpec | dict[str, Any] | None) -> dict[str, Any]:
    """Return normalized `git_backup` settings with defaults and optional provider URL derivation."""
    if isinstance(spec_or_config, ProjectSpec):
        spec: ProjectSpec | None = spec_or_config
        config = spec_or_config.config
    else:
        spec = None
        config = spec_or_config if isinstance(spec_or_config, dict) else {}
    raw = config.get("git_backup") if isinstance(config, dict) else None
    cfg = raw if isinstance(raw, dict) else {}
    merge_cfg = config.get("merge") if isinstance(config, dict) and isinstance(config.get("merge"), dict) else {}
    default_branch = str(
        cfg.get("branch")
        or merge_cfg.get("target_branch")
        or (spec.default_branch if spec is not None else "main")
        or "main"
    ).strip() or "main"
    remote_branch = str(cfg.get("remote_branch") or default_branch).strip() or default_branch
    remote_url = str(cfg.get("remote_url") or "").strip() or None
    if remote_url is None and spec is not None and spec.provider == "github":
        remote_url = f"https://{spec.host}/{spec.repository_slug}.git"
    token_env = str(cfg.get("token_env") or "").strip() or None
    return {
        "enabled": cfg.get("enabled") is True,
        "remote_url": remote_url,
        "branch": default_branch,
        "remote_branch": remote_branch,
        "token_env": token_env,
        "username": str(cfg.get("username") or GIT_BACKUP_DEFAULT_USERNAME).strip() or GIT_BACKUP_DEFAULT_USERNAME,
        "push_on_land": cfg.get("push_on_land", True) is True,
        "interval_seconds": int(cfg.get("interval_seconds", GIT_BACKUP_DEFAULT_INTERVAL_SECONDS)),
        "retry_backoff_seconds": int(
            cfg.get("retry_backoff_seconds", GIT_BACKUP_DEFAULT_RETRY_BACKOFF_SECONDS)
        ),
        "timeout_seconds": int(cfg.get("timeout_seconds", GIT_BACKUP_DEFAULT_TIMEOUT_SECONDS)),
    }


def is_git_backup_enabled(config: dict[str, Any] | None) -> bool:
    """Return True only when `config.git_backup.enabled == True`."""
    return resolve_git_backup_config(config)["enabled"]


DEFAULT_SUMMARY_LANGUAGE = "en"
_BCP47_TAG_RE = re.compile(
    r"^[A-Za-z]{2,3}(?:-[A-Za-z]{4})?(?:-(?:[A-Za-z]{2}|\d{3}))?(?:-(?:[A-Za-z0-9]{5,8}|\d[A-Za-z0-9]{3}))*$"
)


def validate_language_tag(raw: Any, label: str = "summary_language") -> str:
    """Validate and canonicalize a BCP-47 language tag (e.g. 'en', 'zh-CN', 'ja')."""
    tag = check_text(raw, label, max_len=32, allow_whitespace=False)
    require(_BCP47_TAG_RE.fullmatch(tag) is not None, f"{label} must be a valid BCP-47 language tag (e.g. en, zh-CN)")
    parts = tag.split("-")
    canonical = [parts[0].lower()]
    for part in parts[1:]:
        if len(part) == 4 and part.isalpha():
            canonical.append(part.capitalize())
        elif len(part) == 2 and part.isalpha():
            canonical.append(part.upper())
        else:
            canonical.append(part.lower())
    return "-".join(canonical)


def resolve_project_summary_language(config: dict[str, Any] | None) -> str:
    """Resolve the project-level human summary language (open-source default: 'en')."""
    if isinstance(config, dict):
        for key in ("summary_language", "language"):
            raw = config.get(key)
            if raw is not None and (not isinstance(raw, str) or raw.strip()):
                return validate_language_tag(raw, f"config.{key}")
    return DEFAULT_SUMMARY_LANGUAGE


COMPOUND_SUBFEATURES: tuple[str, ...] = ("collect", "distill", "inject_author", "inject_review")
_COMPOUND_INT_LIMITS = {
    # default, minimum, maximum
    "max_injected_cards": (1, 0, 2),
    "max_injected_bytes": (800, 120, 2400),
    "card_review_days": (30, 7, 180),
    "holdout_pct": (0, 0, 50),
    "fast_min_independent_families": (2, 1, 20),
    "fast_coalesce_seconds": (1800, 0, 86400),
    "fast_cooldown_seconds": (21600, 300, 604800),
    "fast_max_runs_per_24h": (2, 1, 12),
    "slow_done_threshold": (50, 5, 1000),
    "slow_min_interval_seconds": (172800, 3600, 2592000),
    "slow_max_interval_seconds": (604800, 86400, 5184000),
    "max_cases_per_batch": (8, 1, 32),
    "max_open_governance_tasks": (1, 0, 10),
    "governance_priority": (80, 10, 500),
    "max_overflow_pointers": (3, 0, 6),
    "max_overflow_bytes": (350, 100, 800),
    "slow_max_active_cards": (20, 5, 100),
    "slow_max_cards_per_dir": (3, 2, 20),
    "slow_pending_proposals_threshold": (6, 2, 30),
    "slow_expired_cards_threshold": (2, 1, 20),
    "min_evidence_tasks_for_proposal": (1, 1, 10),
}
_COMPOUND_DEFAULTS = {
    **dict.fromkeys(("enabled", *COMPOUND_SUBFEATURES), False),
    **{k: bounds[0] for k, bounds in _COMPOUND_INT_LIMITS.items()},
    "solutions_dir": "docs/solutions",
    "test_conventions_path": None,
    "summary_language": None,
    "fast_done_ratio": 0.3,
    "reviewer_profile": None,
    "governance_labels": None,
    "governance_docs_labels": None,
    "auto_create_governance_tasks": False,
    "allow_guard_test_proposals": True,
    "pause_distill_on_backlog": False,
}


def _compound_relative_path(value: Any, key: str) -> str:
    label = f"config.compound.{key}"
    path = check_text(value, label, max_len=160)
    require(not path.startswith("/") and ".." not in path.split("/") and "\\" not in path
            and path.isprintable(), f"{label} must be a relative POSIX path")
    return Path(path).as_posix()


def validate_compound_config(raw: Any) -> dict[str, Any]:
    require(isinstance(raw, dict), "config.compound must be a mapping")
    require(all(isinstance(k, str) for k in raw), "config.compound keys must be strings")
    obj = check_exact_keys(raw, required=set(), optional=set(_COMPOUND_DEFAULTS), label="config.compound")
    out = dict(obj)
    for key in (
        "enabled", "auto_create_governance_tasks", "allow_guard_test_proposals",
        "pause_distill_on_backlog", *COMPOUND_SUBFEATURES,
    ):
        if key in obj:
            require(type(obj[key]) is bool, f"config.compound.{key} must be a boolean")
    for key, (_, low, high) in _COMPOUND_INT_LIMITS.items():
        if key in obj:
            require(type(obj[key]) is int and low <= obj[key] <= high,
                    f"config.compound.{key} must be an integer {low}..{high}")
    if "fast_done_ratio" in obj:
        v = obj["fast_done_ratio"]
        require(type(v) in (int, float) and 0.05 <= v <= 2.0,
                "config.compound.fast_done_ratio must be a finite number 0.05..2.0")
        out["fast_done_ratio"] = float(v)
    if "solutions_dir" in obj:
        out["solutions_dir"] = _compound_relative_path(obj["solutions_dir"], "solutions_dir")
    if obj.get("test_conventions_path") is not None:
        out["test_conventions_path"] = _compound_relative_path(obj["test_conventions_path"], "test_conventions_path")
    if obj.get("summary_language") is not None:
        out["summary_language"] = validate_language_tag(obj["summary_language"], "config.compound.summary_language")
    if obj.get("reviewer_profile") is not None:
        out["reviewer_profile"] = check_text(obj["reviewer_profile"], "config.compound.reviewer_profile",
                                             max_len=80, allow_whitespace=False)
    for key in ("governance_labels", "governance_docs_labels"):
        labels = obj.get(key)
        if labels is None:
            continue
        require(isinstance(labels, list) and len(labels) <= 8,
                f"config.compound.{key} must be a list of at most eight strings")
        for label in labels:
            require(isinstance(label, str) and label and label.isprintable()
                    and not any(c.isspace() for c in label), f"invalid config.compound.{key} item")
        out[key] = list(dict.fromkeys(labels))
    resolved = _COMPOUND_DEFAULTS | out
    require(resolved["slow_max_interval_seconds"] >= resolved["slow_min_interval_seconds"],
            "config.compound.slow_max_interval_seconds must be >= slow_min_interval_seconds")
    return out


def resolve_compound_config(config: dict[str, Any] | None) -> dict[str, Any]:
    if not config or "compound" not in config:
        return dict(_COMPOUND_DEFAULTS)
    return _COMPOUND_DEFAULTS | validate_compound_config(config["compound"])


def resolve_compound_summary_language(config: dict[str, Any] | None) -> str:
    """Resolve effective compound human summary language: compound override -> project -> 'en'."""
    override = resolve_compound_config(config).get("summary_language")
    if override:
        return str(override)
    return resolve_project_summary_language(config)


def is_compound_enabled(config: dict[str, Any] | None) -> bool:
    return resolve_compound_config(config)["enabled"] is True


def is_compound_subfeature_enabled(config: dict[str, Any] | None, feature: str) -> bool:
    require(feature in COMPOUND_SUBFEATURES, f"unknown compound subfeature: {feature}")
    cfg = resolve_compound_config(config)
    return cfg["enabled"] is True and cfg[feature] is True


def _validate_project_config(config: dict[str, Any], provider: str, adapter: str) -> dict[str, Any]:
    validate_policy(config, provider, adapter)
    result = dict(config)
    for lang_key in ("summary_language", "language"):
        if lang_key in result and result[lang_key] is not None:
            result[lang_key] = validate_language_tag(result[lang_key], f"config.{lang_key}")
    if "compound" in result:
        result["compound"] = validate_compound_config(result["compound"])
    if "patrol" in result:
        result["patrol"] = validate_patrol_config(result["patrol"])
    if "operator_notify" in result:
        result["operator_notify"] = validate_operator_notify_config(result["operator_notify"])
    if "git_backup" in result:
        result["git_backup"] = validate_git_backup_config(result["git_backup"])
    if "resources" in result:
        result["resources"] = validate_resources_config(result["resources"])
    return result


@dataclass(frozen=True)
class ProjectSpec:
    project_id: str
    provider: str
    host: str
    repository_id: str
    repository_slug: str
    default_branch: str
    adapter: str
    config: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "provider": self.provider,
            "host": self.host,
            "repository_id": self.repository_id,
            "repository_slug": self.repository_slug,
            "default_branch": self.default_branch,
            "adapter": self.adapter,
            "config": self.config,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ProjectSpec:
        require(isinstance(raw, dict), "project manifest must be an object")
        # Support either flat JSON or structured TOML ([project] + [verify]/[review]/[merge]/[wake])
        header = raw.get("project", raw)
        require(isinstance(header, dict), "project header must be a mapping")
        nested = raw.get("config", {})
        require(isinstance(nested, dict), "project config must be a mapping")
        extra_config = dict(nested)
        header_fields = {"id", "project_id", "provider", "host", "repo", "repository_id", "repository_slug",
                         "default_branch", "adapter", "config", "state", "created_at", "updated_at"}
        sections = {k: v for k, v in header.items() if k not in header_fields}
        if header is not raw:
            for key, value in raw.items():
                if key not in ("project", "config"):
                    require(key not in sections, f"duplicate policy field {key}")
                    sections[key] = value
        for key, value in sections.items():
            require(key not in extra_config, f"duplicate policy field {key}")
            extra_config[key] = value

        project_id = check_slug(header.get("id", header.get("project_id")), "project.id")
        provider = check_text(header.get("provider", "local"), "project.provider", allow_whitespace=False)
        require(provider in PROVIDERS, f"unsupported provider: {provider}")
        host = check_text(
            header.get("host", "github.com" if provider == "github" else "localhost"),
            "project.host",
            allow_whitespace=False,
        )
        repo_slug = check_repo_slug(
            header.get("repo", header.get("repository_slug", f"local/{project_id}")),
            "project.repo",
        )
        repo_id = check_text(
            str(header.get("repository_id", repo_slug)),
            "project.repository_id",
            allow_whitespace=False,
        )
        default_branch = check_text(
            header.get("default_branch", "main"),
            "project.default_branch",
            allow_whitespace=False,
        )
        adapter = check_slug(header.get("adapter", "generic.v1"), "project.adapter")
        return cls(
            project_id=project_id,
            provider=provider,
            host=host,
            repository_id=repo_id,
            repository_slug=repo_slug,
            default_branch=default_branch,
            adapter=adapter,
            config=_validate_project_config(extra_config, provider, adapter),
        )

    @classmethod
    def from_file(cls, path: Path) -> ProjectSpec:
        return cls.from_dict(load_config_file(path))


@dataclass(frozen=True)
class RegisteredProject:
    spec: ProjectSpec
    state: str
    created_at: float
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.spec.to_dict(),
            "state": self.state,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class ProjectRegistry:
    def __init__(self, db: StateDB) -> None:
        self.db = db

    def register(self, spec: ProjectSpec, *, now: float | None = None) -> RegisteredProject:
        ts = time.time() if now is None else now
        eff_config = _validate_project_config(spec.config, spec.provider, spec.adapter)
        config_payload = {
            "default_branch": spec.default_branch,
            "config": eff_config,
        }
        config_json = canonical_text(config_payload)
        with self.db.write() as conn:
            existing = conn.execute(
                "SELECT * FROM projects WHERE project_id = ?", (spec.project_id,)
            ).fetchone()
            if existing is not None:
                if (
                    existing["provider"] == spec.provider
                    and existing["host"] == spec.host
                    and existing["repository_id"] == spec.repository_id
                    and existing["repository_slug"] == spec.repository_slug
                    and existing["adapter"] == spec.adapter
                    and existing["config_json"] == config_json
                ):
                    return self._row_to_project(existing)
                raise ConflictError(
                    f"project '{spec.project_id}' already exists with different configuration"
                )
            dup_repo = conn.execute(
                "SELECT project_id FROM projects WHERE provider = ? AND host = ? AND repository_id = ?",
                (spec.provider, spec.host, spec.repository_id),
            ).fetchone()
            if dup_repo is not None:
                raise ConflictError(
                    f"repository {spec.provider}/{spec.host}/{spec.repository_id} "
                    f"is already registered to project '{dup_repo['project_id']}'"
                )
            conn.execute(
                "INSERT INTO projects("
                "project_id, provider, host, repository_id, repository_slug, "
                "adapter, config_json, state, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)",
                (
                    spec.project_id,
                    spec.provider,
                    spec.host,
                    spec.repository_id,
                    spec.repository_slug,
                    spec.adapter,
                    config_json,
                    ts,
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM projects WHERE project_id = ?", (spec.project_id,)
            ).fetchone()
        if is_patrol_enabled(eff_config):
            self._schedule_initial_patrol(spec.project_id, ts, eff_config["patrol"])
        return self._row_to_project(row)

    def update_config(self, spec: ProjectSpec, *, expected_updated_at: float | None = None, now: float | None = None) -> RegisteredProject:
        """Update mutable adapter/config fields for an existing project without changing its repo identity."""
        ts = time.time() if now is None else now
        eff_config = _validate_project_config(spec.config, spec.provider, spec.adapter)
        config_json = canonical_text(
            {"default_branch": spec.default_branch, "config": eff_config}
        )
        with self.db.write() as conn:
            existing = conn.execute(
                "SELECT * FROM projects WHERE project_id = ?", (spec.project_id,)
            ).fetchone()
            if existing is None:
                raise NotFoundError(f"project not found: {spec.project_id}")
            if expected_updated_at is not None and expected_updated_at != existing["updated_at"]:
                raise ConflictError("project changed since it was read")
            if (
                existing["provider"] != spec.provider
                or existing["host"] != spec.host
                or existing["repository_id"] != spec.repository_id
            ):
                raise ConflictError("cannot change immutable repository identity of registered project")
            # Changing coordination policy invalidates old observations. Preserve
            # revision ordering across a rollback without keeping old payloads.
            old = self._row_to_project(existing).spec.config
            if any(old.get(k) != eff_config.get(k) for k in ("tasks", "merge", "protected_paths", "goal_catalog")):
                conn.execute("UPDATE kv_state SET version=version+1, value_inline='{}', value_cas_sha256=NULL, "
                             "updated_at=? WHERE project_id=? AND namespace=?", (ts, spec.project_id, PATH_OBSERVATIONS))
            # Even two updates within the same clock tick need distinct CAS versions.
            ts = max(ts, math.nextafter(existing["updated_at"], math.inf))
            conn.execute(
                "UPDATE projects SET repository_slug = ?, adapter = ?, config_json = ?, updated_at = ? "
                "WHERE project_id = ?",
                (spec.repository_slug, spec.adapter, config_json, ts, spec.project_id),
            )
            row = conn.execute(
                "SELECT * FROM projects WHERE project_id = ?", (spec.project_id,)
            ).fetchone()
        if (
            row["state"] == "active"
            and is_patrol_enabled(eff_config)
            and eff_config["patrol"] != self._row_to_project(existing).spec.config.get("patrol")
        ):
            self._schedule_initial_patrol(spec.project_id, ts, eff_config["patrol"])
        return self._row_to_project(row)

    def _schedule_initial_patrol(self, project_id: str, now: float, policy: dict) -> None:
        schedules = ScheduleStore(self.db)
        try:
            previous = schedules.get(project_id, "patrol")
        except NotFoundError:
            previous = None
        interval = policy.get("interval_seconds", previous.interval_seconds if previous else 300)
        if previous is None or interval != previous.interval_seconds:
            schedules.upsert(project_id=project_id, schedule_id="patrol", kind="patrol", interval_seconds=interval,
                             payload=previous.payload if previous else {}, enabled=previous.enabled if previous else True,
                             now=now)
        seq = self.db.bump_patrol_event_seq(project_id, reason="patrol_enabled", now=now)
        OperationEngine(self.db).submit(
            project_id=project_id,
            operation_id=f"patrol:enabled:{seq}",
            aggregate_key="schedule:patrol",
            kind="patrol",
            payload={},
            authority={"source": "event", "reason": "patrol_enabled"},
            now=now,
        )

    def get(self, project_id: str, *, conn: sqlite3.Connection | None = None) -> RegisteredProject:
        with (self.db.read() if conn is None else nullcontext(conn)) as conn:
            row = conn.execute(
                "SELECT * FROM projects WHERE project_id = ?", (project_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError(f"project not found: {project_id}")
            return self._row_to_project(row)

    def list(self) -> list[RegisteredProject]:
        with self.db.read() as conn:
            rows = conn.execute("SELECT * FROM projects ORDER BY project_id").fetchall()
            return [self._row_to_project(r) for r in rows]

    def set_state(
        self,
        project_id: str,
        state: str,
        *,
        now: float | None = None,
        on_resume: Callable[[sqlite3.Connection, float], Any] | None = None,
    ) -> RegisteredProject:
        if state not in ("active", "paused"):
            raise ValidationError(f"invalid project state: {state}")
        ts = time.time() if now is None else now
        with self.db.write() as conn:
            existing = conn.execute("SELECT state, updated_at FROM projects WHERE project_id = ?", (project_id,)).fetchone()
            if existing is None:
                raise NotFoundError(f"project not found: {project_id}")
            ts = max(ts, math.nextafter(existing["updated_at"], math.inf))
            conn.execute(
                "UPDATE projects SET state = ?, updated_at = ? WHERE project_id = ?",
                (state, ts, project_id),
            )
            if existing["state"] == "paused" and state == "active" and on_resume is not None:
                on_resume(conn, ts)
            row = conn.execute(
                "SELECT * FROM projects WHERE project_id = ?", (project_id,)
            ).fetchone()
            return self._row_to_project(row)

    @staticmethod
    def _row_to_project(row: Any) -> RegisteredProject:
        cfg = loads_strict_json(row["config_json"])
        spec = ProjectSpec(
            project_id=row["project_id"],
            provider=row["provider"],
            host=row["host"],
            repository_id=row["repository_id"],
            repository_slug=row["repository_slug"],
            default_branch=cfg.get("default_branch", "main"),
            adapter=row["adapter"],
            config=cfg.get("config", {}),
        )
        return RegisteredProject(
            spec=spec,
            state=row["state"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )


def project_repo_targets(project: Any) -> list[tuple[Path, str]]:
    """Extract `(repo_path, target_branch)` pairs configured on a RegisteredProject or ProjectSpec."""
    spec = getattr(project, "spec", project)
    cfg = getattr(spec, "config", None)
    if not isinstance(cfg, dict):
        cfg = {}
    merge_cfg = cfg.get("merge") if isinstance(cfg.get("merge"), dict) else {}
    verify_cfg = cfg.get("verify") if isinstance(cfg.get("verify"), dict) else {}
    cat_cfg = cfg.get("goal_catalog") if isinstance(cfg.get("goal_catalog"), dict) else {}
    target_branch = str(
        merge_cfg.get("target_branch") or getattr(spec, "default_branch", None) or "main"
    ).strip() or "main"

    raw_paths = [
        verify_cfg.get("repo_path"),
        merge_cfg.get("repo_path"),
        cat_cfg.get("repo_path"),
        cfg.get("bare_repo"),
        cfg.get("repo_root"),
        getattr(spec, "bare_repo", None),
        getattr(spec, "repo_root", None),
        getattr(project, "bare_repo", None),
        getattr(project, "repo_root", None),
    ]
    targets: list[tuple[Path, str]] = []
    for raw in raw_paths:
        if raw is None:
            continue
        s = str(raw).strip()
        if not s:
            continue
        targets.append((Path(s), target_branch))
    return targets
