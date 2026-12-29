"""Parse declarative verification commands once for registration and plan selection."""

import keyword
import uuid
from dataclasses import fields
from typing import Any

from .contracts import CheckCommand, ServiceSpec, check_size_spec, reject_removed_tmpfs
from .errors import ValidationError
from .path_glob import matches_globs
from .schema import check_docker_image, check_exact_keys, check_finite_number, check_safe_relpath, require


def new_verify_attempt_id() -> str:
    return f"verify:rerun:{uuid.uuid4().hex}"


class VerificationSkipped(ValidationError):
    """The configured path rules explicitly permit this change to skip verification."""


def string_list(value, path, *, paths=False, argv=False):
    require(isinstance(value, list), f"{path} must be a list of strings")
    result = []
    for index, item in enumerate(value):
        label = f"{path}[{index}]"
        require(isinstance(item, str) and (argv or item.strip()), f"{label} must be a string")
        if paths:
            prefix = "!" if item.startswith("!") else ""
            item = prefix + check_safe_relpath(item.removeprefix("!"), label)
        result.append(item)
    return result


def parse_commands(cfg: dict[str, Any], *, full=False):
    rows = cfg.get("commands", [])
    require(isinstance(rows, list), "verify.commands must be a list")
    names = set()
    allowed = {field.name for field in fields(CheckCommand)} - {"argv", "cwd_rel"}
    for index, item in enumerate(rows):
        label = f"verify.commands[{index}]"
        reject_removed_tmpfs(item, label)
        check_exact_keys(item, required=set(), optional=allowed | {"cmd", "cwd", "paths", "full_timeout_seconds"}, label=label)
        argv = string_list(item.get("cmd"), f"{label}.cmd", argv=True)
        require(argv and argv[0].strip(), f"{label}.cmd must contain an executable")
        patterns = string_list(item.get("paths", []), f"{label}.paths", paths=True)
        name = item.get("name", f"check-{index + 1}")
        require(isinstance(name, str) and name not in names, f"{label}.name invalid or duplicate: {name!r}")
        names.add(name)
        data = {key: cfg[key] for key in ("pg_url_env", "pg_url_scheme", "runtime_profile") if key in cfg}
        if cfg.get("tmpfs_size") is not None:
            data["tmpfs_size"] = cfg["tmpfs_size"]
        data.update(item, name=name, argv=argv, cwd_rel=item.get("cwd", "."))
        if "input_paths" in item:
            data["input_paths"] = string_list(item["input_paths"], f"{label}.input_paths", paths=True)
        for key in ("timeout_seconds", "full_timeout_seconds"):
            if key in item:
                require(check_finite_number(item[key], f"{label}.{key}") > 0, f"{label}.{key} must be positive")
        if full:
            data["timeout_seconds"] = item.get("full_timeout_seconds", item.get("timeout_seconds", cfg.get("full_timeout_seconds", 300)))
        for key in ("stage", "pids_limit", "pg_max_connections"):
            if key in item:
                require(type(item[key]) is int and item[key] >= 0, f"{label}.{key} must be a non-negative integer")
        if "needs_postgres" in item:
            require(type(item["needs_postgres"]) is bool, f"{label}.needs_postgres must be a boolean")
        services = item.get("services", [])
        require(isinstance(services, list), f"{label}.services must be a list")
        for j, service in enumerate(services):
            reject_removed_tmpfs(service, f"{label}.services[{j}]")
            try:
                ServiceSpec.from_dict(service)
            except ValidationError as exc:
                raise ValidationError(f"{label}.services[{j}]: {exc}") from exc
        try:
            command = CheckCommand.from_dict(data)
        except (TypeError, ValueError, ValidationError) as exc:
            raise ValidationError(f"{label}: {exc}") from exc
        yield command, patterns


def verify_strategy(cfg):
    value = cfg.get("strategy", "commands")
    require(value in ("commands", "python_monorepo"), f"verify.strategy: unsupported value {value!r}")
    return value


def verify_executor(cfg, *, default="local_sandbox"):
    if cfg.get("strategy") == "python_monorepo":
        default = "docker_host"
    return cfg.get("executor", default)


def validate_verify(cfg, *, generic):
    require(isinstance(cfg, dict), "verify must be a mapping")
    reject_removed_tmpfs(cfg, "verify")
    if cfg.get("tmpfs_size") is not None:
        check_size_spec(cfg["tmpfs_size"], "verify.tmpfs_size")
    for key in ("lane_resources", "full_lane_resources"):
        lanes = cfg.get(key, {})
        require(isinstance(lanes, dict), f"verify.{key} must be a mapping")
        for lane, resources in lanes.items():
            path = f"verify.{key}.{lane}"
            reject_removed_tmpfs(resources, path)
            if isinstance(resources, dict) and resources.get("tmpfs_size") is not None:
                check_size_spec(resources["tmpfs_size"], f"{path}.tmpfs_size")
    strategy = verify_strategy(cfg)
    if "docker_image" in cfg and cfg["docker_image"] is not None:
        check_docker_image(cfg["docker_image"], "verify.docker_image")
    if "repo_path" in cfg:
        require(isinstance(cfg["repo_path"], str), "verify.repo_path must be a string")
    if (path := cfg.get("coverage_index_path")) is not None:
        require(isinstance(path, str) and bool(path.strip()), "verify.coverage_index_path must be a non-empty string")
    if "required_workflows" in cfg:
        string_list(cfg["required_workflows"], "verify.required_workflows")
    lanes = cfg.get("lane_commands", {})
    require(isinstance(lanes, dict), "verify.lane_commands must be a mapping")
    for name, argv in lanes.items():
        string_list(argv, f"verify.lane_commands.{name}", argv=True)
        require(argv and argv[0].strip(), f"verify.lane_commands.{name} requires an executable")
    executor = verify_executor(cfg)
    require(executor in ("local_sandbox", "docker_host", "github_actions"), f"verify.executor: unsupported {executor!r}")
    for key in ("skip_when_unmatched", "fail_fast"):
        if key in cfg:
            require(type(cfg[key]) is bool, f"verify.{key} must be a boolean")
    if "full_timeout_seconds" in cfg:
        require(check_finite_number(cfg["full_timeout_seconds"], "verify.full_timeout_seconds") > 0,
                "verify.full_timeout_seconds must be positive")
    for family in ("fast", "integration"):
        threshold = f"targeted_{family}_shard_threshold"
        limit = f"max_targeted_{family}_shards"
        if threshold in cfg:
            require(type(cfg[threshold]) is int and cfg[threshold] >= 0,
                    f"verify.{threshold} must be a non-negative integer")
        if limit in cfg:
            require(type(cfg[limit]) is int and cfg[limit] >= 1,
                    f"verify.{limit} must be a positive integer")
    key = "targeted_integration_shard_min_seconds"
    if key in cfg:
        require(check_finite_number(cfg[key], f"verify.{key}") >= 0, f"verify.{key} must be non-negative")
    if "split_non_pg_integration" in cfg and cfg["split_non_pg_integration"] is not None:
        require(
            type(cfg["split_non_pg_integration"]) is bool,
            "verify.split_non_pg_integration must be a boolean",
        )
    if (flag := cfg.get("pg_requirement_flag")) is not None:
        require(
            isinstance(flag, str) and flag.isascii() and flag.isidentifier() and not keyword.iskeyword(flag),
            "verify.pg_requirement_flag must be a Python identifier (ASCII)",
        )
    if "pg_integration_markers" in cfg and cfg["pg_integration_markers"] is not None:
        string_list(cfg["pg_integration_markers"], "verify.pg_integration_markers")
    if "core_governance_input_paths" in cfg and cfg["core_governance_input_paths"] is not None:
        string_list(cfg["core_governance_input_paths"], "verify.core_governance_input_paths", paths=True)
    if "incremental_lint_argv" in cfg and cfg["incremental_lint_argv"] is not None:
        lint_argv = string_list(cfg["incremental_lint_argv"], "verify.incremental_lint_argv", argv=True)
        if lint_argv:
            require(bool(lint_argv[0].strip()), "verify.incremental_lint_argv requires an executable")
    commands = tuple(parse_commands(cfg))
    early = string_list(cfg.get("before_review", []), "verify.before_review")
    require(len(set(early)) == len(early), "verify.before_review must use distinct command names")
    if generic and strategy == "commands":
        eligible = {cmd.name for cmd, _ in commands if cmd.stage == 0 and not cmd.effective_services()}
        require(set(early) <= eligible, "verify.before_review requires declared stage-zero checks without services")
    if generic and strategy == "commands" and executor != "github_actions" and not commands:
        raise ValidationError("verify.commands: no_verify_commands_configured")


def matching_commands(cfg, changed_files, mode):
    for command, patterns in parse_commands(cfg, full=mode == "full"):
        matched = [path for path in changed_files if matches_globs(path, patterns)] if patterns else []
        if mode == "full" or not patterns or not changed_files or matched:
            yield command, patterns, matched


def select_commands(cfg, changed_files, mode):
    return tuple(command for command, _, _ in matching_commands(cfg, changed_files, mode))


def require_selected_commands(commands, cfg, *, executor, changed_files, mode):
    if commands or executor == "github_actions":
        return
    if mode == "targeted" and changed_files and cfg.get("skip_when_unmatched") is True:
        raise VerificationSkipped("skip_when_unmatched: no_matching_commands_for_changed_files")
    raise ValidationError("no_matching_commands_for_changed_files")


def effective_commands(cfg):
    """Canonical manifest representation of the commands the two verification modes run."""
    result = []
    for (cmd, patterns), (full, _) in zip(parse_commands(cfg), parse_commands(cfg, full=True), strict=True):
        defaults = CheckCommand(name=cmd.name, argv=cmd.argv).to_dict()
        row = {"name": cmd.name, "cmd": list(cmd.argv)}
        for field, value in cmd.to_dict().items():
            if field not in defaults or defaults[field] != value:
                row["cwd" if field == "cwd_rel" else field] = value
        if full.timeout_seconds != cmd.timeout_seconds:
            row["full_timeout_seconds"] = full.timeout_seconds
        if patterns:
            row["paths"] = patterns
        result.append(row)
    return result
