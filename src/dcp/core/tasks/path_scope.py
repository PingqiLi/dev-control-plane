"""Task path policy for explicit scopes, legacy split exceptions and opt-in coordination.

Only trusted delivery diffs can authorize changes. A worktree report uses the
same path rules to identify risks early, but it never proves what was changed.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from ..policy import resolve_path_mode, resolve_path_settings, resolve_protected_paths
from .models import is_shared_non_exclusive_path, normalize_owned_paths, paths_overlap

DEFAULT_NEW_TEST_PREFIXES: tuple[str, ...] = ("tests",)


# Enable only when Land, including the worker and final write, supports
# retrying blocked deliveries. A manifest cannot advertise unsupported behavior.
ADAPTIVE_DELIVERY_ENABLED = True


def path_capabilities(config: Mapping[str, Any] | None) -> dict[str, Any]:
    mode = resolve_path_mode(config)
    caps = {"mode": mode, "observations": mode == "adaptive",
            "automatic_delivery": mode == "adaptive" and ADAPTIVE_DELIVERY_ENABLED}
    if (config or {}).get("tasks", {}).get("parallel_paths"):
        caps["parallel_paths"] = True
    return caps


@dataclass(frozen=True)
class PathScopePolicy:
    """Project-level policy governing auto-allowed new split modules and standalone tests."""

    allow_new_sibling_splits: bool = True
    allow_new_test_files: bool = True
    new_test_prefixes: tuple[str, ...] = DEFAULT_NEW_TEST_PREFIXES
    protected_paths: tuple[str, ...] = ()
    mode: str = "legacy"
    adaptive_paths: tuple[str, ...] | None = None
    parallel_paths: bool = False
    # Only new acquisitions use this rule. Changing the list does not change
    # delivery permissions or invalidate a fence for an existing claim.
    exclusive_path_prefixes: tuple[str, ...] = field(default=(), compare=False)


def _norm_rel(path: str) -> str:
    clean = path.replace("\\", "/")
    while clean.startswith("./"):
        clean = clean[2:]
    return clean.strip("/")


def is_concrete_file_path(path: str) -> bool:
    """Return True when a repo-relative path looks like a concrete file (has a non-hidden extension)."""
    norm = _norm_rel(path)
    if not norm or norm == ".":
        return False
    name = norm.rsplit("/", 1)[-1]
    if not name or name.startswith(".") or name.endswith("."):
        return False
    return bool(PurePosixPath(name).suffix)


def resolve_path_scope_policy(project_config: Mapping[str, Any] | None) -> PathScopePolicy:
    """Build declarative path-scope policy from project configuration (project-agnostic)."""
    cfg = project_config if isinstance(project_config, Mapping) else {}
    tasks = cfg.get("tasks") if isinstance(cfg.get("tasks"), Mapping) else {}
    allow_splits = bool(tasks.get("allow_new_sibling_splits", True))
    allow_tests = bool(tasks.get("allow_new_test_files", True))
    raw_prefixes = tasks.get("new_test_prefixes")
    if raw_prefixes is None:
        prefixes = DEFAULT_NEW_TEST_PREFIXES
    elif isinstance(raw_prefixes, str):
        prefixes = normalize_owned_paths([raw_prefixes]) if raw_prefixes.strip() else ()
    elif isinstance(raw_prefixes, (list, tuple)):
        prefixes = normalize_owned_paths([p for p in raw_prefixes if isinstance(p, str) and p.strip()])
    else:
        prefixes = DEFAULT_NEW_TEST_PREFIXES
    mode, exclusive_prefixes = resolve_path_settings(cfg)
    protected = list(resolve_protected_paths(cfg))
    if mode == "adaptive":
        for key in ("serialized_path_prefixes", "frozen_migration_prefixes"):
            values = cfg.get("merge", {}).get(key) or ()
            protected.extend(normalize_owned_paths([values] if isinstance(values, str) else values))
    return PathScopePolicy(
        allow_new_sibling_splits=allow_splits,
        allow_new_test_files=allow_tests,
        new_test_prefixes=prefixes,
        protected_paths=tuple(dict.fromkeys(protected)),
        mode=mode,
        parallel_paths=tasks.get("parallel_paths", False),
        exclusive_path_prefixes=exclusive_prefixes,
        adaptive_paths=normalize_owned_paths(tasks["adaptive_paths"]) if "adaptive_paths" in tasks else None,
    )


def is_sibling_split_path(candidate: str, owned_paths: Iterable[str]) -> bool:
    """Return True if candidate is a sibling file or `<stem>/` subpackage module of an owned file.

    Never allows escaping from a directory-only owned path into its parent directory,
    never allows adding files at the repository root, and never jumps into unrelated subdirectories.
    """
    cand = _norm_rel(candidate)
    if not cand or "/" not in cand:
        return False
    cand_parent = cand.rsplit("/", 1)[0]
    for raw_owned in owned_paths:
        owned = _norm_rel(raw_owned)
        if not owned or "/" not in owned or not is_concrete_file_path(owned):
            continue
        owned_parent, owned_name = owned.rsplit("/", 1)
        if cand_parent == owned_parent:
            return True
        stem = PurePosixPath(owned_name).stem
        if stem and not stem.startswith("__") and cand.startswith(f"{owned_parent}/{stem}/"):
            return True
    return False


def is_new_test_path(candidate: str, test_prefixes: Iterable[str]) -> bool:
    """Return True if candidate resides strictly inside one of the configured test prefixes."""
    cand = _norm_rel(candidate)
    if not cand or "/" not in cand:
        return False
    for raw_prefix in test_prefixes:
        prefix = _norm_rel(raw_prefix)
        if not prefix or prefix == ".":
            continue
        if cand.startswith(prefix + "/"):
            return True
    return False


def sensitive_path(path: str, policy: PathScopePolicy) -> bool:
    if any(paths_overlap(path, prefix) for prefix in policy.protected_paths):
        return True
    if policy.mode != "adaptive":
        return False
    parts = PurePosixPath(path).parts
    return (not parts or path.startswith(".") or path.startswith("/") or "\\" in path or ".." in parts
            or parts[-1] in {"conftest.py", "__init__.py", "pytest.ini", "tox.ini", "setup.cfg",
                             "pyproject.toml", "Jenkinsfile", "azure-pipelines.yml", "bitbucket-pipelines.yml"})


def requires_path_declaration(path: str, policy: PathScopePolicy, *, added: bool) -> bool:
    """Protected or high-impact files cannot obtain permission from discovery."""
    if sensitive_path(path, policy):
        return True
    if policy.mode != "adaptive":
        return False
    if policy.adaptive_paths is not None and not is_shared_non_exclusive_path(
        path, shared_patterns=policy.adaptive_paths
    ):
        return True
    if not added:
        return False
    if is_new_test_path(path, policy.new_test_prefixes):
        return not policy.allow_new_test_files
    return not policy.allow_new_sibling_splits


def is_allowed_new_split_or_test_path(
    candidate: str,
    owned_paths: Iterable[str],
    *,
    policy: PathScopePolicy,
    other_exclusive_paths: Iterable[str] = (),
    other_shared_paths: Iterable[str] = (),
) -> bool:
    """Check whether a verified newly-added file may auto-pass outside declared owned_paths."""
    cand = _norm_rel(candidate)
    if not cand:
        return False
    if policy.mode in ("strict", "read_only") or requires_path_declaration(candidate, policy, added=True):
        return False
    if any(paths_overlap(cand, held) for held in other_exclusive_paths):
        return False
    if any(_norm_rel(held) == cand for held in other_shared_paths):
        return False
    if policy.mode == "adaptive" and ADAPTIVE_DELIVERY_ENABLED:
        return True
    if policy.allow_new_test_files and is_new_test_path(cand, policy.new_test_prefixes):
        return True
    if policy.allow_new_sibling_splits and is_sibling_split_path(cand, owned_paths):
        return True
    return False


def find_paths_outside_owned(
    changed_paths: Sequence[str] | Iterable[str],
    owned_paths: Sequence[str] | Iterable[str],
    *,
    added_paths: Iterable[str] = (),
    policy: PathScopePolicy | None = None,
    other_exclusive_paths: Iterable[str] = (),
    other_shared_paths: Iterable[str] = (),
) -> list[str]:
    """Return changes outside every declared subtree (and auto-allowed new split/test paths), in input order."""
    owned = tuple(owned_paths)
    if policy is not None and policy.mode == "read_only":
        return list(changed_paths)
    if not owned and (policy is None or policy.mode == "legacy"):
        # Historical tasks without a plan can deliver ordinary paths, but
        # absence of a declaration never authorizes a protected subtree.
        protected = policy.protected_paths if policy else ()
        return [p for p in changed_paths if any(paths_overlap(p, q) for q in protected)]
    added_norm = {_norm_rel(p) for p in added_paths} if added_paths else set()
    other_excl = tuple(other_exclusive_paths)
    other_sh = tuple(other_shared_paths)
    outside: list[str] = []
    for path in changed_paths:
        if is_shared_non_exclusive_path(path, shared_patterns=owned):
            continue
        if (policy is not None and policy.mode == "adaptive" and ADAPTIVE_DELIVERY_ENABLED
                and _norm_rel(path) not in added_norm and not requires_path_declaration(path, policy, added=False)
                and not any(paths_overlap(path, held) for held in other_excl)):
            continue
        if (
            policy is not None
            and added_norm
            and _norm_rel(path) in added_norm
            and is_allowed_new_split_or_test_path(
                path,
                owned,
                policy=policy,
                other_exclusive_paths=other_excl,
                other_shared_paths=other_sh,
            )
        ):
            continue
        outside.append(path)
    return outside
