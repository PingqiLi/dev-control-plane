"""Project review sections, signoff policy and pre-land path/label routing."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from .errors import ValidationError
from .path_glob import matches_globs as _matches_globs
from .schema import check_exact_keys, check_slug, require
from .verify_policy import string_list


_REVIEW_PROFILES = ("code_strict", "artifact_integrity")
_ALLOWED_REVIEW_KEYS = frozenset({
    "mode", "min_approvals", "settlement_window_seconds", "blocking_severities",
    "optional_review", "pre_land", "post_land", "signoff",
})
_ROUTING_FIELDS = ("review_profiles", "non_code_globs", "production_input_globs", "executable_globs",
                   "high_impact_path_prefixes", "exempt_labels", "min_changed_files", "skip_on_lock_key",
                   "route_on_rework", "custom_review_profiles", "profile_routing_rules", "parallel_first_pass")
_CODE_EXTENSIONS = frozenset(
    ".py .pyi .sh .bash .zsh .fish .ps1 .bat .cmd .js .cjs .mjs .ts .mts .cts .tsx .jsx .swift .go "
    ".rs .sql .dockerfile .c .cc .cpp .cxx .h .hpp .java .kt .scala .rb .php .pl .lua .cs .m .mm "
    ".r .ex .exs .dart .vue .svelte .exe .dll .so .dylib .wasm .jar .class".split()
)


BLOCKING_SEVERITIES = frozenset({"P0", "P1", "P2", "P3", "unknown"})


def review_severity(value):
    severity = str(value).upper()
    return severity if severity in BLOCKING_SEVERITIES else "unknown"


def _section(config, key, path):
    value = config.get(key, {}) if config is not None else {}
    if not isinstance(value, dict):
        raise ValidationError(f"{path} must be a mapping")
    return value


def review_cfg(config):
    # Workers can read manifests registered before this schema was installed.
    # Reject them before an absent pre_land section could turn a gated review off.
    if config is not None:
        for key, section in (("acceptance_review", "post_land"), ("acceptance_rules", "signoff")):
            if key in config:
                raise ValidationError(f"{key} has been unified under review.{section}")
        delivery = config.get("delivery")
        if "delivery.pre_land_review" in config or (isinstance(delivery, dict) and "pre_land_review" in delivery):
            raise ValidationError("delivery.pre_land_review has been unified under review.pre_land")
        if "delivery" in config:
            raise ValidationError("delivery section has been removed; use top-level delivery_mode and review.pre_land")
    review = _section(config, "review", "review")
    for key, section in (("pre_land_review", "pre_land"), ("acceptance_review", "post_land"), ("acceptance_rules", "signoff")):
        if key in review:
            raise ValidationError(f"review.{key} has been unified under review.{section}")
    if "settlement_seconds" in review:
        raise ValidationError("review.settlement_seconds has been removed; use review.settlement_window_seconds")
    return check_exact_keys(review, required=set(), optional=_ALLOWED_REVIEW_KEYS, label="review")


def review_pre_land_cfg(config):
    return _section(review_cfg(config), "pre_land", "review.pre_land")


def review_post_land_cfg(config):
    return _section(review_cfg(config), "post_land", "review.post_land")


def review_signoff_cfg(config):
    return _section(review_cfg(config), "signoff", "review.signoff")


def public_review_settings(config):
    """Project only the manifest fields intended for explain and the contributor guide."""
    gate = review_cfg(config)
    post = review_post_land_cfg(config)
    return {
        **{key: gate[key] for key in ("min_approvals", "settlement_window_seconds", "blocking_severities",
                                      "optional_review") if key in gate},
        "post_land": {key: post[key] for key in ("enabled", "review_scope", "default_reviewers", "fallback_reviewers",
                                                 "rubric_notes", "path_rubrics") if key in post},
        "signoff": review_signoff_cfg(config),
    }


def with_review_section(config, **sections):
    """Copy a project config with the specified review sections replaced."""
    return {**config, "review": {**review_cfg(config), **sections}}


_ALLOWED_ACCEPTANCE_RULE_KEYS = frozenset(
    {
        "default_requires_acceptance",
        "require_acceptance_max_priority",
        "require_acceptance_labels",
        "exempt_labels",
        "human_signoff_labels",
        "human_signoff_paths",
        "human_signoff_anchors",
        "auto_accept_when_goal_awarded",
    }
)


def candidate_reviewer_config(config):
    """Pre-land inherits the post-land reviewer catalog, with optional stage-specific overrides."""
    pre = review_pre_land_cfg(config)
    overrides = {k: pre[k] for k in ("default_reviewers", "fallback_reviewers", "auto_route_by_author",
                                      "disabled_reviewers", "default_author_family") if k in pre}
    post = review_post_land_cfg(config)
    if "reviewers" in pre:
        require(isinstance(pre["reviewers"], dict), "review.pre_land.reviewers must be a mapping")
        overrides["reviewers"] = {**post.get("reviewers", {}), **pre["reviewers"]}
    return with_review_section(config or {}, post_land={**post, **overrides}) if overrides else config


def validate_signoff(raw: Any) -> None:
    """Validate the declarative human signoff and independent acceptance rules."""
    if not isinstance(raw, dict):
        raise ValidationError("review.signoff must be a JSON object")
    unknown = sorted(set(raw.keys()) - _ALLOWED_ACCEPTANCE_RULE_KEYS)
    if unknown:
        raise ValidationError(f"review.signoff contains unsupported keys: {unknown}")

    for bool_key in ("default_requires_acceptance", "human_signoff_anchors", "auto_accept_when_goal_awarded"):
        if bool_key in raw and not isinstance(raw[bool_key], bool):
            raise ValidationError(f"review.signoff.{bool_key} must be a boolean")

    if "require_acceptance_max_priority" in raw and raw["require_acceptance_max_priority"] is not None:
        mp = raw["require_acceptance_max_priority"]
        if type(mp) is not int or mp < 0 or mp > 10000:
            raise ValidationError(
                "review.signoff.require_acceptance_max_priority must be an integer between 0 and 10000"
            )

    for list_key in ("require_acceptance_labels", "exempt_labels", "human_signoff_labels", "human_signoff_paths"):
        if list_key in raw and raw[list_key] is not None:
            val = raw[list_key]
            if not isinstance(val, list) or any(not isinstance(x, str) or not x.strip() for x in val):
                raise ValidationError(f"review.signoff.{list_key} must be a list of non-empty strings")


def _matches_path_prefix(path: str, prefix: str) -> bool:
    if not path or not prefix:
        return False
    if prefix.endswith("/"):
        return path.startswith(prefix)
    return path == prefix or path.startswith(prefix + "/")


def _production_path(cfg, path, *, owned_scope=False):
    prefixes = cfg.get("high_impact_path_prefixes", ())
    return (any(_matches_path_prefix(path, prefix) for prefix in prefixes)
            or (owned_scope and any(path.rstrip("/*") == prefix.rstrip("/") for prefix in prefixes))
            or _matches_globs(path, cfg.get("production_input_globs", ())))


def _safe_non_code_path(cfg, path, *, owned_scope=False):
    if not isinstance(path, str) or not path.strip():
        return False
    name = Path(path).name.lower()
    return not (_production_path(cfg, path, owned_scope=owned_scope) or Path(name).suffix in _CODE_EXTENSIONS
                or name.startswith("dockerfile") or name in ("makefile", "jenkinsfile", "rakefile")
                or _matches_globs(path, cfg.get("executable_globs", ())))


def _safe_scope_path(cfg, path):
    if not _safe_non_code_path(cfg, path, owned_scope=True):
        return False
    # An owned scope can also name a directory itself or end in /* or /**.
    root = path.rstrip("/*")
    return not root or root == path or _safe_non_code_path(cfg, root)


def review_route(cfg, changed_files, task, *, owned_scope=False):
    """Return the profile, its checklist, and the rule that selected it (if explicit)."""
    files = changed_files if isinstance(changed_files, (tuple, list)) else ()
    safe_path = _safe_scope_path if owned_scope else _safe_non_code_path
    safe = bool(files) and all(safe_path(cfg, path) for path in files)
    packet = task if isinstance(task, dict) else {}
    ctx = getattr(task, "context", None) or packet.get("context") or {}
    labels = {str(label).casefold() for label in (ctx.get("labels") or packet.get("labels") or ())}
    locked = ctx.get("locked_rework_findings") or packet.get("locked_rework_findings")
    for rule in cfg.get("profile_routing_rules", ()):
        profile = rule["profile"]
        # An exemption always requires positive evidence, even for an opted-out rule.
        if not safe and (profile == "exempt" or (profile != "code_strict" and rule.get("require_non_code", True))):
            continue
        if rule.get("match_labels") and not any(label.casefold() in labels for label in rule["match_labels"]):
            continue
        prefixes = tuple(rule.get("match_path_prefixes", ()))
        globs = rule.get("match_globs", ())
        if (prefixes or globs) and (not files or not all(
            isinstance(path, str) and path
            and (not prefixes or any(_matches_path_prefix(path, p) for p in prefixes))
            and (not globs or _matches_globs(path, globs)) for path in files
        )):
            continue
        if locked and profile == "exempt":
            return "code_strict", None, None
        return profile, cfg.get("custom_review_profiles", {}).get(profile), rule
    if safe and not locked and any(label.casefold() in labels for label in cfg.get("exempt_labels", ())):
        return "exempt", None, None
    if (safe and "artifact_integrity" in cfg.get("review_profiles", _REVIEW_PROFILES)
            and all(_matches_globs(path, cfg.get("non_code_globs", ())) for path in files)):
        return "artifact_integrity", None, None
    return "code_strict", None, None


def resolve_review_profile_and_spec(cfg, changed_files, task=None, *, owned_scope=False) -> tuple[str, dict[str, Any] | None]:
    profile, spec, _ = review_route(cfg, changed_files, task, owned_scope=owned_scope)
    return profile, spec


def _seconds(value: Any, name: str, *, maximum: float = sys.float_info.max, allow_zero: bool = False) -> float:
    if (type(value) not in (float, int) or not (0 <= value <= maximum)
            or (not allow_zero and value == 0)):
        raise ValidationError(f"invalid {name}")
    return float(value)


def _policy_text(value, key):
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"review.pre_land.{key} requires non-empty text")
    return value.strip()


def _policy_strings(spec, key, *, required=False, scope=""):
    field = f"{scope}.{key}" if scope else key
    values = spec.get(key, [])
    if not isinstance(values, list) or (required and not values):
        raise ValidationError(f"review.pre_land.{field} requires a list of non-empty strings")
    return [_policy_text(value, f"{field}[{index}]") for index, value in enumerate(values)]


def _policy_bool(spec, key, default, *, scope=""):
    field = f"{scope}.{key}" if scope else key
    value = spec.get(key, default)
    if type(value) is not bool:
        raise ValidationError(f"review.pre_land.{field} must be a boolean")
    return value


def _normalize_routing(cfg):
    profiles = {}
    declared = cfg.get("custom_review_profiles", {})
    if not isinstance(declared, dict):
        raise ValidationError("review.pre_land.custom_review_profiles requires a mapping")
    for name, spec in declared.items():
        scope = f"custom_review_profiles.{name}"
        check_slug(name, f"review.pre_land.{scope}")
        if name in (*_REVIEW_PROFILES, "exempt"):
            raise ValidationError(f"review.pre_land.{scope}: custom review profile name is reserved")
        if not isinstance(spec, dict) or spec.get("mode") != "scoped_checklist":
            raise ValidationError(f"review.pre_land.{scope}.mode must be scoped_checklist")
        profiles[name] = {
            "mode": spec["mode"], "summary": _policy_text(spec.get("summary"), f"{scope}.summary"),
            "focus_checks": _policy_strings(spec, "focus_checks", required=True, scope=scope),
            "explicitly_out_of_scope": _policy_strings(spec, "explicitly_out_of_scope", scope=scope),
            **({"blocker_criteria": _policy_text(spec["blocker_criteria"], f"{scope}.blocker_criteria")}
               if "blocker_criteria" in spec else {}),
            "allow_reject_on_major": _policy_bool(spec, "allow_reject_on_major", False, scope=scope),
            "non_blocking_outside_owned_paths": _policy_bool(spec, "non_blocking_outside_owned_paths", True, scope=scope),
            "route_in_pre_land": _policy_bool(spec, "route_in_pre_land", True, scope=scope),
        }
    raw_rules = cfg.get("profile_routing_rules", [])
    if not isinstance(raw_rules, list):
        raise ValidationError("review.pre_land.profile_routing_rules requires an ordered list")
    rules = []
    for index, rule in enumerate(raw_rules):
        if not isinstance(rule, dict) or rule.get("profile") not in (*_REVIEW_PROFILES, "exempt", *profiles):
            raise ValidationError(f"review.pre_land.profile_routing_rules[{index}].profile: unknown profile in profile_routing_rules")
        scope = f"profile_routing_rules[{index}]"
        check_exact_keys(rule, required={"profile"}, optional={
            "match_labels", "match_path_prefixes", "match_globs", "require_non_code", "guidance", "route_in_pre_land",
        }, label=f"review.pre_land.{scope}")
        matchers = {key: _policy_strings(rule, key, scope=scope) for key in ("match_labels", "match_path_prefixes", "match_globs")}
        for key in ("match_globs", "match_path_prefixes"):
            string_list(matchers[key], f"review.pre_land.{scope}.{key}", paths=True)
        if not any(matchers.values()):
            raise ValidationError(f"review.pre_land.{scope}: profile routing rule requires at least one matcher")
        normalized = {**matchers, "profile": rule["profile"], "require_non_code": _policy_bool(rule, "require_non_code", True, scope=scope)}
        if "guidance" in rule:
            normalized["guidance"] = _policy_text(rule["guidance"], f"{scope}.guidance")
        if "route_in_pre_land" in rule:
            normalized["route_in_pre_land"] = _policy_bool(rule, "route_in_pre_land", True, scope=scope)
        rules.append(normalized)
    return {**({"exempt_guidance": _policy_text(cfg["exempt_guidance"], "exempt_guidance")} if "exempt_guidance" in cfg else {}),
            **({"custom_review_profiles": profiles} if "custom_review_profiles" in cfg else {}),
            **({"profile_routing_rules": rules} if "profile_routing_rules" in cfg else {})}


def resolve_pre_land(config) -> dict[str, Any]:
    cfg = review_pre_land_cfg(config)
    if cfg.get("executor", "local") not in ("local", "remote_pull"):
        raise ValidationError("review.pre_land.executor must be local or remote_pull")
    if cfg.get("mode", "off") not in ("off", "shadow", "gated"):
        raise ValidationError("review.pre_land.mode must be off, shadow or gated")
    _seconds(cfg.get("remote_poll_interval_seconds", 1.0), "review.pre_land.remote_poll_interval_seconds", maximum=30)
    _seconds(cfg.get("job_ttl_seconds", 86400.0), "review.pre_land.job_ttl_seconds")
    total_timeout = _seconds(cfg.get("timeout_seconds", 300), "review.pre_land.timeout_seconds")
    queue_timeout = _seconds(cfg.get("queue_wait_timeout_seconds", 1800.0), "review.pre_land.queue_wait_timeout_seconds")
    attempts = cfg.get("max_claim_attempts", 2)
    if type(attempts) is not int or not 1 <= attempts <= 20:
        raise ValidationError("review.pre_land.max_claim_attempts must be an integer in [1, 20]")
    if cfg.get("reviewer_timeout_seconds") is not None:
        rev_timeout = _seconds(cfg["reviewer_timeout_seconds"], "review.pre_land.reviewer_timeout_seconds")
        if rev_timeout > total_timeout:
            raise ValidationError("review.pre_land.reviewer_timeout_seconds cannot exceed timeout_seconds")
    if "parallel_first_pass" in cfg and type(cfg["parallel_first_pass"]) is not bool:
        raise ValidationError("review.pre_land.parallel_first_pass must be a boolean")
    for key in ("allow_skip_ci_direct_done", "allow_skip_ci_auto_split", "route_on_rework", "skip_on_lock_key"):
        if cfg.get(key) is not None and type(cfg[key]) is not bool:
            raise ValidationError(f"review.pre_land.{key} must be a boolean")
    threshold = cfg.get("min_changed_files")
    if threshold is not None and (type(threshold) is not int or threshold < 0):
        raise ValidationError("review.pre_land.min_changed_files requires a non-negative integer")
    for key in ("non_code_globs", "production_input_globs", "high_impact_path_prefixes", "executable_globs", "exempt_labels"):
        string_list(cfg.get(key, []), f"review.pre_land.{key}", paths=key != "exempt_labels")
    profiles = cfg.get("review_profiles", list(_REVIEW_PROFILES))
    if not isinstance(profiles, (list, dict)):
        raise ValidationError("invalid review.pre_land.review_profiles")
    for index, profile in enumerate(profiles):
        if profile not in _REVIEW_PROFILES:
            raise ValidationError(f"review.pre_land.review_profiles[{index}]: unknown profile {profile!r}")
    # Only profile names are part of the worker contract, including for mapping declarations.
    normalized = {**cfg, **_normalize_routing(cfg), "queue_wait_timeout_seconds": queue_timeout, "max_claim_attempts": attempts}
    if isinstance(profiles, dict):
        normalized["review_profiles"] = sorted(profiles)
    return normalized


def gated_review_route(cfg, files, task, lock_key, *, verified=True, owned_scope: bool = False):
    """A configured selector is sufficient. Without selectors gated mode reviews every candidate."""
    ctx = task.context if hasattr(task, "context") else task.get("context", {})
    rework = bool(ctx.get("locked_rework_findings")) or int(ctx.get("review_reject_count") or 0) >= 1
    impact = any(_production_path(cfg, path, owned_scope=owned_scope) for path in files)
    threshold = cfg.get("min_changed_files")
    if threshold is not None and (type(threshold) is not int or threshold < 0):
        raise ValidationError("min_changed_files requires a non-negative integer")
    high_risk = rework or impact
    profile, spec, rule = review_route(cfg, files if verified else (), task, owned_scope=owned_scope)
    if profile == "exempt":
        return "policy_exempt", False
    if lock_key and cfg.get("skip_on_lock_key", True) is True:
        return "serial_lock", high_risk
    if impact or ctx.get("locked_rework_findings"):
        return None, True
    if profile != "code_strict" and rule:
        if rule.get("route_in_pre_land", spec.get("route_in_pre_land", True) if spec else True):
            return None, high_risk
    if cfg.get("route_on_rework") and rework:
        return None, True
    if threshold is not None:
        if len(files) < threshold:
            return "outside_review_route", high_risk
    elif (cfg.get("route_on_rework") or cfg.get("high_impact_path_prefixes")) and not cfg.get("non_code_globs"):
        return "outside_review_route", high_risk
    return None, high_risk
