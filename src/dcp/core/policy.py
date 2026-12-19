"""Project policy shared by manifest validation, execution, and presentation."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import PureWindowsPath

from .harness_policy import local_harness_settings, validate_harnesses
from .review_policy import BLOCKING_SEVERITIES, candidate_reviewer_config, resolve_pre_land, review_cfg, review_post_land_cfg, review_signoff_cfg, validate_signoff
from .reviewer_defaults import DEFAULT_REVIEWER_PROFILES
from .schema import check_branch_name, check_finite_number, check_positive_int, check_safe_relpath, require
from .verify_policy import effective_commands, string_list, validate_verify, verify_executor


def delivery_mode_for(provider, config):
    merge = config.get("merge", {})
    require(isinstance(merge, Mapping), "merge must be a mapping")
    local_only = merge.get("local_only", False)
    require(type(local_only) is bool, "merge.local_only must be a boolean")
    local = provider == "local" or local_only
    mode = config.get("delivery_mode", "local_main" if local else "github_pr")
    require(mode in ("local_main", "github_pr"), "delivery_mode must be local_main or github_pr")
    require(not local or mode == "local_main", "delivery_mode conflicts with local provider or merge.local_only")
    return mode


def resolve_protected_paths(config):
    if not isinstance(config, Mapping):
        return ()
    paths = []
    for field, values in (
        ("protected_paths", config.get("protected_paths", [])),
        ("merge.migration_prefixes", config.get("merge", {}).get("migration_prefixes", [])),
    ):
        if isinstance(values, str) and field == "merge.migration_prefixes":
            values = [values]
        require(isinstance(values, (list, tuple)), f"{field} must be a list")
        for index, value in enumerate(values):
            if field == "protected_paths":
                require(isinstance(value, str) and not value.startswith("!") and not any(c in value for c in "*?["),
                        f"{field}[{index}] must be a concrete repository path or directory prefix")
            paths.append(check_safe_relpath(value, f"{field}[{index}]"))
    catalog = config.get("goal_catalog", {})
    if isinstance(catalog, Mapping) and "repo_relpath" in catalog:
        paths.append(check_safe_relpath(catalog["repo_relpath"], "goal_catalog.repo_relpath"))
    return tuple(dict.fromkeys(paths))


def check_exclusive_path(value, label):
    """Apply the same literal path grammar to project grants and claim requests."""
    path = check_safe_relpath(value, label)
    require(path != "." and not path.startswith(("-", "!")) and not PureWindowsPath(path).drive
            and not any(c in path for c in "*?[]\\"),
            f"{label} must contain literal paths below the repository root")
    return path


def resolve_path_settings(config) -> tuple[str, tuple[str, ...]]:
    """Validate the configured mode and the exceptions for new exclusive requests."""
    tasks = (config or {}).get("tasks", {})
    require(isinstance(tasks, Mapping), "tasks must be a mapping")
    mode = tasks.get("path_mode", "legacy")
    require(mode in ("legacy", "strict", "read_only", "adaptive"),
            "tasks.path_mode must be legacy, strict, read_only or adaptive")
    parallel = tasks.get("parallel_paths", False)
    require(type(parallel) is bool, "tasks.parallel_paths must be a boolean")
    require(not parallel or mode == "adaptive", "tasks.parallel_paths requires adaptive path mode")
    if "exclusive_path_prefixes" not in tasks:
        return mode, ()
    prefixes = tasks["exclusive_path_prefixes"]
    require(parallel, "tasks.exclusive_path_prefixes requires tasks.parallel_paths")
    require(isinstance(prefixes, list), "tasks.exclusive_path_prefixes must be a list")
    return mode, tuple(dict.fromkeys(check_exclusive_path(p, "tasks.exclusive_path_prefixes") for p in prefixes))


def resolve_path_mode(config):
    """Resolve task path permissions from the registered project alone."""
    return resolve_path_settings(config)[0]


def validate_policy(config, provider, adapter):
    require("pytest_tmpfs_size" not in config, "pytest_tmpfs_size has been removed; use verify.tmpfs_size")
    validate_harnesses(config.get("harnesses", {}))
    review = review_cfg(config)
    for key in ("verify", "merge", "goal_catalog"):
        if key in config:
            require(isinstance(config[key], dict), f"{key} must be a mapping")
    delivery_mode_for(provider, config)
    resolve_protected_paths(config)
    resolve_path_mode(config)
    tasks = config.get("tasks", {})
    for switch in ("allow_new_sibling_splits", "allow_new_test_files"):
        if switch in tasks:
            require(type(tasks[switch]) is bool, f"tasks.{switch} must be a boolean")
    if "adaptive_paths" in tasks:
        roots = tasks["adaptive_paths"]
        require(isinstance(roots, list), "tasks.adaptive_paths must be a list")
        for path in roots:
            path = check_safe_relpath(path, "tasks.adaptive_paths")
            require(not any(c in path for c in "*?[\\"), "tasks.adaptive_paths must contain literal paths")
    if "global_conventions" in tasks:
        convs = tasks["global_conventions"]
        require(isinstance(convs, list) and len(convs) <= 16,
                "tasks.global_conventions must be a list of at most 16 entries")
        for idx, item in enumerate(convs):
            require(isinstance(item, str) and 0 < len(item.strip()) <= 320,
                    f"tasks.global_conventions[{idx}] must be a non-empty string (<= 320 chars)")
    if "verify" in config:
        validate_verify(config["verify"], generic=adapter == "generic.v1")
    if "mode" in review:
        require(review["mode"] in ("none", "optional", "github_approval", "strict_single_gen", "strict"),
                "review.mode is unsupported")
    if "optional_review" in review:
        require(type(review["optional_review"]) is bool, "review.optional_review must be a boolean")
    if "min_approvals" in review:
        check_positive_int(review["min_approvals"], "review.min_approvals")
    if "blocking_severities" in review:
        for severity in string_list(review["blocking_severities"], "review.blocking_severities"):
            require(severity in BLOCKING_SEVERITIES, f"review.blocking_severities: invalid severity {severity!r}")
    if "settlement_window_seconds" in review:
        require(check_finite_number(review["settlement_window_seconds"], "review.settlement_window_seconds") >= 0,
                "review.settlement_window_seconds must be non-negative")
    merge = config.get("merge", {})
    if "target_branch" in merge:
        check_branch_name(merge["target_branch"], "merge.target_branch")
    resolve_pre_land(config)
    validate_signoff(review_signoff_cfg(config))
    acceptance = review_post_land_cfg(config)
    if "enabled" in acceptance:
        require(type(acceptance["enabled"]) is bool, "review.post_land.enabled must be a boolean")
    require(acceptance.get("bounded_repair", "off") in ("off", "shadow", "enabled"),
            "review.post_land.bounded_repair must be off, shadow or enabled")
    _validate_reviewer_catalog(acceptance)
    candidate = candidate_reviewer_config(config)
    if candidate is not config:
        _validate_reviewer_catalog(review_post_land_cfg(candidate), "review.pre_land")


def _validate_reviewer_catalog(acceptance, section="review.post_land"):
    reviewers = acceptance.get("reviewers", {})
    require(isinstance(reviewers, dict), f"{section}.reviewers must be a mapping")
    if acceptance.get("default_reviewers") or acceptance.get("fallback_reviewers"):
        _, local_reviewers = local_harness_settings()
        reviewers = {**local_reviewers, **reviewers}
    known = DEFAULT_REVIEWER_PROFILES.keys() - reviewers.keys()
    for key, profile in reviewers.items():
        field = f"{section}.reviewers.{key}"
        require(isinstance(profile, dict), f"{field} must be a mapping")
        require("binary" not in profile, f"{field}.binary belongs in machine-local harness configuration")
        harness = profile.get("harness") or profile.get("cli")
        require(isinstance(harness, str) and harness.strip(), f"{field}.cli or harness must be a non-empty string")
        if "family" in profile:
            require(isinstance(profile["family"], str) and profile["family"].strip(), f"{field}.family must be text")
        if "author_default" in profile:
            require(type(profile["author_default"]) is bool, f"{field}.author_default must be a boolean")
        model = profile.get("model")
        require(isinstance(model, str) and model.strip(), f"{field}.model must be a non-empty string")
        identifier = profile.get("id", key)
        require(isinstance(identifier, str) and identifier.strip(), f"{field}.id must be a non-empty string")
        known.add(identifier.strip())
    validate_reviewer_references(acceptance, known, section)


def validate_reviewer_references(acceptance, known, section="review.post_land"):
    for key in ("default_reviewers", "fallback_reviewers"):
        field = f"{section}.{key}"
        for index, profile in enumerate(string_list(acceptance.get(key, []), field)):
            require(profile in known, f"{field}[{index}]: unknown reviewer profile {profile!r}")


def effective_config(spec):
    """Materialize effective policy without mutating the stored manifest."""
    cfg = dict(spec.config)
    cfg["delivery_mode"] = delivery_mode_for(spec.provider, cfg)
    cfg["protected_paths"] = list(resolve_protected_paths(cfg))
    cfg["review"] = {**review_cfg(cfg), "pre_land": {"mode": "off", **resolve_pre_land(cfg)},
                     "post_land": review_post_land_cfg(cfg), "signoff": review_signoff_cfg(cfg)}
    if spec.adapter == "generic.v1":
        cfg["review"] = {"mode": "optional", **cfg["review"]}
        cfg["verify"] = {"strategy": "commands", **cfg.get("verify", {})}
        cfg["verify"]["executor"] = verify_executor(cfg["verify"])
        cfg["verify"]["commands"] = effective_commands(cfg["verify"])
        cfg["verify"].setdefault("skip_when_unmatched", False)
    return cfg
