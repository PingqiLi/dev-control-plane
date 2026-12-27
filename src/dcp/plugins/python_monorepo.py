"""Project-agnostic Python monorepo path classifier, Git reverse-import test selector & lane planner.

Design principles:
- Everyday development (`mode="targeted"`, default for `dcp verify` and `dcp land`) never
  silently explodes into full unit + integration suites.
- Discovers genuinely relevant tests directly from the bare Git repo at `commit_sha`
  (zero checkout) via:
  1. Directly modified test files and member `conftest.py` subtrees (always included, uncapped),
  2. Declarative `ownership_map` & migration/schema contracts,
  3. Reverse-import `git grep` + 1-hop helper expansion + filename/subsystem mirrors,
  4. Fast core governance guards vs full governance directory only when governance
     infrastructure changes.
- Full regression (`mode="full"`) is reserved for explicit `dcp verify --full` and
  scheduled runs, with uv workspace `pyproject.toml` dependency closure for per-domain
  lane-cache reuse.
- Every project-level default is encapsulated in `PythonMonorepoPreset` and declaratively
  overridable via `spec.config["verify"]` (and `spec.config["merge"]["migration_prefixes"]`).
"""

from __future__ import annotations

import ast
import fnmatch
import os
import re
import subprocess
import tomllib
from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from ..core.contracts import CheckCommand, RunSpec
from ..core.errors import ValidationError
from ..core.projects import ProjectSpec
from ..core.test_failures import active_failure_boost
from ..core.test_timings import FileTimings
from ..core.verify_policy import require_selected_commands, select_commands, validate_verify, verify_executor
from .python_coverage_index import load_coverage_index, load_recently_changed_tests, select_tests_from_coverage_index
from .python_monorepo_cache import (
    WorkspaceSourceGraph,
    _is_frontend_dir,
    _member_dependencies,
    _normalized_name,
    compute_targeted_lane_inputs,
    inspect_workspace_source_graph,
    read_git_blob_sizes,
)
from .python_monorepo_git import confirm_imports, import_patterns, target_blob_bytes
from .python_monorepo_lanes import (
    DEFAULT_PG_INTEGRATION_MARKERS,
    assemble_monorepo_commands,
    build_incremental_lint_command,
    plan_integration_nopg_split,
)
from .python_monorepo_sharding import Shards, plan_targeted_shards
from .python_test_inputs import collect_test_cache_inputs, merge_tiered_targets
from .python_wiring import _WIRING_ENTRYPOINT_GLOBS, _hollow_call_kwargs, inspect_python_wiring_in_git

DEFAULT_WORKSPACE_ROOTS: tuple[str, ...] = ("packages", "domains", "apps")
DEFAULT_LEGACY_SRC_ROOTS: tuple[str, ...] = ("src",)
DEFAULT_LEGACY_FAST_ROOTS: tuple[str, ...] = ("tests/unit", "tests/property")
DEFAULT_LEGACY_INTEGRATION_ROOTS: tuple[str, ...] = ("tests/integration",)
DEFAULT_WORKFLOW_PREFIXES: tuple[str, ...] = (".github/workflows/",)
DEFAULT_FULL_TRIGGERS: tuple[str, ...] = (
    "pyproject.toml",
    "uv.lock",
    "tests/conftest.py",
    "tests/unit/conftest.py",
)
DEFAULT_BROAD_PYTEST_PATH_ARGS: frozenset[str] = frozenset(
    {
        "tests",
        "tests/unit",
        "tests/property",
        "tests/integration",
    }
)
DEFAULT_DOCS_PREFIXES: tuple[str, ...] = ("docs/", ".agents/")

_GENERIC_STEMS = frozenset(
    {
        "__init__",
        "__main__",
        "app",
        "auth",
        "base",
        "book",
        "cache",
        "cli",
        "common",
        "config",
        "configs",
        "conftest",
        "constants",
        "data",
        "deps",
        "errors",
        "eval",
        "events",
        "exceptions",
        "gate",
        "helpers",
        "live",
        "main",
        "models",
        "node",
        "order",
        "paths",
        "plan",
        "pool",
        "protocol",
        "report",
        "risk",
        "routing",
        "runs",
        "schema",
        "schemas",
        "service",
        "state",
        "store",
        "tasks",
        "types",
        "utils",
    }
)


@dataclass(frozen=True)
class PythonMonorepoPreset:
    """Immutable project-level defaults for `PythonMonorepoVerifyProvider`."""

    workspace_roots: tuple[str, ...] = DEFAULT_WORKSPACE_ROOTS
    legacy_src_roots: tuple[str, ...] = DEFAULT_LEGACY_SRC_ROOTS
    legacy_fast_roots: tuple[str, ...] = DEFAULT_LEGACY_FAST_ROOTS
    legacy_integration_roots: tuple[str, ...] = DEFAULT_LEGACY_INTEGRATION_ROOTS
    subsystem_package_prefix: tuple[str, ...] = ()
    migration_prefixes: tuple[str, ...] = ()
    migration_extra_prefixes: tuple[str, ...] = ()
    schema_trigger_paths: tuple[str, ...] = ()
    schema_unit_tests: tuple[str, ...] = ()
    frontend_prefixes: tuple[str, ...] = ()
    frontend_shared_prefixes: tuple[str, ...] = ()
    frontend_cwd: str = ""
    workflow_prefixes: tuple[str, ...] = DEFAULT_WORKFLOW_PREFIXES
    governance_dir: str = ""
    full_governance_prefixes: tuple[str, ...] = ()
    core_governance_tests: tuple[str, ...] = ()
    governance_input_paths: tuple[str, ...] = ()
    core_governance_input_paths: tuple[str, ...] = ()
    full_triggers: tuple[str, ...] = DEFAULT_FULL_TRIGGERS
    broad_pytest_path_args: frozenset[str] = DEFAULT_BROAD_PYTEST_PATH_ARGS
    pg_url_env: str = "DATABASE_URL"
    pg_url_scheme: str = "postgresql"
    default_shared_cache_key: str | None = None
    default_docker_image: str | None = None
    docs_prefixes: tuple[str, ...] = DEFAULT_DOCS_PREFIXES
    split_non_pg_integration: bool = False
    pg_integration_markers: tuple[str, ...] = DEFAULT_PG_INTEGRATION_MARKERS
    incremental_lint_argv: tuple[str, ...] = ()

    @property
    def legacy_test_roots(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((*self.legacy_fast_roots, *self.legacy_integration_roots)))

    @property
    def extra_member_prefixes(self) -> tuple[tuple[str, str], ...]:
        prefixes: list[tuple[str, str]] = []
        for root in (*self.legacy_src_roots, *self.legacy_fast_roots, *self.legacy_integration_roots):
            parts = root.strip("/").split("/")
            if len(parts) == 3 and parts[2] in ("src", "tests"):
                pair = (parts[0], parts[1])
                if pair not in prefixes:
                    prefixes.append(pair)
        return tuple(prefixes)

    @property
    def effective_broad_pytest_path_args(self) -> frozenset[str]:
        extra = set(self.legacy_fast_roots) | set(self.legacy_integration_roots)
        if self.governance_dir:
            extra.add(self.governance_dir.rstrip("/"))
        return self.broad_pytest_path_args | frozenset(extra)


DEFAULT_MONOREPO_PRESET = PythonMonorepoPreset()


def migration_prefixes(
    config: dict[str, Any],
    default: tuple[str, ...] = (),
) -> tuple[str, ...]:
    """Resolve effective migration prefixes (`merge.migration_prefixes` > `verify.migration_prefixes` > `default`)."""
    verify_cfg = config.get("verify") if isinstance(config.get("verify"), dict) else {}
    merge_cfg = config.get("merge") if isinstance(config.get("merge"), dict) else {}
    raw_verify = verify_cfg.get("migration_prefixes")
    verify_prefixes = default if raw_verify is None else tuple(str(p) for p in raw_verify)
    raw_merge = merge_cfg.get("migration_prefixes")
    if raw_merge is None:
        return tuple(verify_prefixes)
    return tuple(str(p) for p in raw_merge)


def _tuple_override(vcfg: dict[str, Any], key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    val = vcfg.get(key)
    if val is None:
        return default
    if isinstance(val, str):
        return (val,) if val else ()
    return tuple(str(x) for x in val)


def _prefix_parts_override(vcfg: dict[str, Any], key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    val = vcfg.get(key)
    if val is None:
        return default
    if isinstance(val, str):
        return tuple(p for p in val.strip("/").split("/") if p)
    return tuple(str(x) for x in val if str(x))


def resolve_preset(preset: PythonMonorepoPreset, config: dict[str, Any]) -> PythonMonorepoPreset:
    """Apply declarative overrides from `spec.config["verify"]` (and `merge.migration_prefixes`)."""
    vcfg = config.get("verify") if isinstance(config.get("verify"), dict) else {}

    eff_fe_prefixes = _tuple_override(vcfg, "frontend_prefixes", preset.frontend_prefixes)
    if "frontend_cwd" in vcfg and vcfg["frontend_cwd"] is not None:
        eff_fe_cwd = str(vcfg["frontend_cwd"]).strip("/")
    elif "frontend_prefixes" in vcfg and vcfg["frontend_prefixes"] is not None:
        eff_fe_cwd = eff_fe_prefixes[0].rstrip("/") if eff_fe_prefixes else ""
    else:
        eff_fe_cwd = preset.frontend_cwd.strip("/") or (eff_fe_prefixes[0].rstrip("/") if eff_fe_prefixes else "")

    raw_gov_dir = vcfg.get("governance_dir")
    eff_gov_dir = preset.governance_dir.strip("/") if raw_gov_dir is None else str(raw_gov_dir).strip("/")

    raw_broad = vcfg.get("broad_pytest_path_args")
    eff_broad = (
        preset.broad_pytest_path_args
        if raw_broad is None
        else frozenset(str(x) for x in raw_broad)
    )

    if "shared_cache_key" in vcfg:
        raw_cache = vcfg.get("shared_cache_key")
    elif "default_shared_cache_key" in vcfg:
        raw_cache = vcfg.get("default_shared_cache_key")
    elif "env_template" in vcfg:
        raw_cache = vcfg.get("env_template")
    else:
        raw_cache = preset.default_shared_cache_key
    eff_cache_key = str(raw_cache) if raw_cache else None

    if "docker_image" in vcfg:
        raw_img = vcfg.get("docker_image")
    elif "default_docker_image" in vcfg:
        raw_img = vcfg.get("default_docker_image")
    else:
        raw_img = preset.default_docker_image
    eff_docker_image = str(raw_img) if raw_img else None

    return PythonMonorepoPreset(
        workspace_roots=_tuple_override(vcfg, "workspace_roots", preset.workspace_roots),
        legacy_src_roots=_tuple_override(vcfg, "legacy_src_roots", preset.legacy_src_roots),
        legacy_fast_roots=_tuple_override(vcfg, "legacy_fast_roots", preset.legacy_fast_roots),
        legacy_integration_roots=_tuple_override(
            vcfg, "legacy_integration_roots", preset.legacy_integration_roots
        ),
        subsystem_package_prefix=_prefix_parts_override(
            vcfg, "subsystem_package_prefix", preset.subsystem_package_prefix
        ),
        migration_prefixes=migration_prefixes(config, default=preset.migration_prefixes),
        migration_extra_prefixes=_tuple_override(
            vcfg, "migration_extra_prefixes", preset.migration_extra_prefixes
        ),
        schema_trigger_paths=_tuple_override(vcfg, "schema_trigger_paths", preset.schema_trigger_paths),
        schema_unit_tests=_tuple_override(vcfg, "schema_unit_tests", preset.schema_unit_tests),
        frontend_prefixes=eff_fe_prefixes,
        frontend_shared_prefixes=_tuple_override(
            vcfg, "frontend_shared_prefixes", preset.frontend_shared_prefixes
        ),
        frontend_cwd=eff_fe_cwd,
        workflow_prefixes=_tuple_override(vcfg, "workflow_prefixes", preset.workflow_prefixes),
        governance_dir=eff_gov_dir,
        full_governance_prefixes=_tuple_override(
            vcfg, "full_governance_prefixes", preset.full_governance_prefixes
        ),
        core_governance_tests=_tuple_override(vcfg, "core_governance_tests", preset.core_governance_tests),
        governance_input_paths=_tuple_override(
            vcfg, "governance_input_paths", preset.governance_input_paths
        ),
        core_governance_input_paths=_tuple_override(
            vcfg, "core_governance_input_paths", preset.core_governance_input_paths
        ),
        full_triggers=_tuple_override(vcfg, "full_triggers", preset.full_triggers),
        broad_pytest_path_args=eff_broad,
        pg_url_env=str(vcfg.get("pg_url_env") or preset.pg_url_env),
        pg_url_scheme=str(vcfg.get("pg_url_scheme") or preset.pg_url_scheme),
        default_shared_cache_key=eff_cache_key,
        default_docker_image=eff_docker_image,
        docs_prefixes=_tuple_override(vcfg, "docs_prefixes", preset.docs_prefixes),
        split_non_pg_integration=(
            bool(vcfg["split_non_pg_integration"])
            if "split_non_pg_integration" in vcfg and vcfg["split_non_pg_integration"] is not None
            else preset.split_non_pg_integration
        ),
        pg_integration_markers=_tuple_override(
            vcfg, "pg_integration_markers", preset.pg_integration_markers
        ),
        incremental_lint_argv=_tuple_override(
            vcfg, "incremental_lint_argv", preset.incremental_lint_argv
        ),
    )


@dataclass(frozen=True)
class SelectionPlan:
    lanes: tuple[str, ...]
    targeted_tests: tuple[str, ...]
    full_suite: bool
    has_migration: bool
    reasons: tuple[str, ...]
    targeted_integration_tests: tuple[str, ...] = ()
    targeted_governance_tests: tuple[str, ...] = ()
    targeted_frontend_tests: tuple[str, ...] = ()
    full_recommended: bool = False
    mandatory_tests: tuple[str, ...] = ()
    mandatory_integration_tests: tuple[str, ...] = ()


@dataclass(frozen=True)
class _DiscoveredTargets:
    unit_targets: tuple[str, ...] = ()
    integ_targets: tuple[str, ...] = ()
    mandatory_unit_tests: tuple[str, ...] = ()
    mandatory_integ_tests: tuple[str, ...] = ()
    gov_targets: tuple[str, ...] = ()
    fe_targets: tuple[str, ...] = ()
    full_recommended: bool = False
    reasons: tuple[str, ...] = ()
    index_ok: bool = False


@dataclass(frozen=True)
class _RepoTestIndex:
    unit_tests: frozenset[str]
    integration_tests: frozenset[str]
    governance_tests: frozenset[str]
    frontend_tests: frozenset[str]


def _git_output(repo_path: Path, args: list[str], *, timeout: float = 15.0) -> str | None:
    try:
        return subprocess.check_output(
            ["git", "-C", str(repo_path), *args], stderr=subprocess.DEVNULL, timeout=timeout,
        ).decode("utf-8")
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
        return None


def _git_paths(repo_path: Path, args: list[str]) -> list[str]:
    output = _git_output(repo_path, [args[0], "-z", *args[1:]])
    return (output or "").split("\0")[:-1]


@dataclass(frozen=True)
class _WorkspaceLayout:
    src_roots: tuple[str, ...] = DEFAULT_LEGACY_SRC_ROOTS
    member_tests: tuple[str, ...] = ()
    members: tuple[str, ...] = ()
    shared_inputs: tuple[str, ...] = ()
    directories: frozenset[str] | None = None


def _inspect_workspace(
    repo_path: Path | None,
    commit_sha: str,
    workspace_roots: tuple[str, ...],
    *,
    preset: PythonMonorepoPreset = DEFAULT_MONOREPO_PRESET,
) -> _WorkspaceLayout:
    legacy_src = preset.legacy_src_roots
    legacy_tests = preset.legacy_test_roots
    gov_dir = preset.governance_dir.strip("/")
    fe_prefixes = preset.frontend_prefixes

    if not repo_path or not repo_path.exists() or not commit_sha or commit_sha.startswith("-"):
        return _WorkspaceLayout(src_roots=legacy_src)
    listing = _git_output(repo_path, ["ls-tree", "-z", "--name-only", commit_sha])
    if listing is None:
        return _WorkspaceLayout(src_roots=legacy_src)
    top = listing.split("\0")[:-1]
    roots = tuple(dict.fromkeys(root for root in workspace_roots if root in top))
    ls_dirs = ["ls-tree", "-d", "--name-only", commit_sha, "--"]
    members = _git_paths(repo_path, [*ls_dirs, *(f"{r}/" for r in roots)]) if roots else []
    candidates = (
        *legacy_src,
        *legacy_tests,
        *([gov_dir] if gov_dir else ()),
        *(f"{member}/{kind}" for member in members for kind in ("src", "tests")),
    )
    dirs = frozenset(_git_paths(repo_path, [*ls_dirs, *candidates])) if candidates else frozenset()
    src = sorted(
        d
        for d in dirs
        if d.endswith("/src")
        and d not in legacy_src
        and not _is_frontend_dir(d, fe_prefixes)
    )
    member_tests = tuple(
        sorted(
            d
            for d in dirs
            if d.endswith("/tests") and not _is_frontend_dir(d, fe_prefixes)
        )
    )
    inputs = [r for r in dict.fromkeys(("packages", "domains", *roots)) if r in top and r != "apps"]
    excluded_app_dirs = {
        *(f"{fp.rstrip('/')}/src" for fp in fe_prefixes if fp),
        *legacy_tests,
    }
    # Keep legacy inputs stable. New Python apps, or apps shared with workspace
    # packages, can affect any Python lane through the common PYTHONPATH.
    if "apps" in roots and (
        inputs
        or any(
            d.startswith("apps/") and d not in excluded_app_dirs
            for d in (*src, *member_tests)
        )
    ):
        inputs.append("apps")
    primary_src = legacy_src[:1]
    extra_legacy_src = tuple(p for p in legacy_src[1:] if p in dirs)
    return _WorkspaceLayout(
        src_roots=(*primary_src, *extra_legacy_src, *src),
        member_tests=member_tests,
        members=tuple(members),
        shared_inputs=tuple(inputs),
        directories=dirs,
    )


def _domain_cache_inputs(
    repo: Path,
    commit: str,
    layout: _WorkspaceLayout,
    domains: dict[str, list[str]],
    *,
    preset: PythonMonorepoPreset = DEFAULT_MONOREPO_PRESET,
) -> dict[str, tuple[str, ...]]:
    # Read each member once from the same tree used for test discovery.
    members: dict[str, str] = {}
    requirements: dict[str, tuple[set[str], set[str]]] = {}
    unknown_names = False
    for member in layout.members:
        if _is_frontend_dir(member, preset.frontend_prefixes):
            continue
        raw = _git_output(repo, ["show", f"{commit}:{member}/pyproject.toml"])
        try:
            manifest = tomllib.loads(raw or "")
            name = _normalized_name(manifest["project"]["name"])
        except (KeyError, TypeError, ValueError):
            unknown_names = True
            continue
        if name in members:
            return {}  # Ambiguous normalized name.
        members[name] = member
        try:
            requirements[member] = _member_dependencies(manifest)
        except (AttributeError, KeyError, TypeError, ValueError):
            continue  # Any lane reaching this member must run without reuse.

    top_src = {r for r in preset.legacy_src_roots if "/" not in r and r}
    shared = {"packages", *top_src, "pyproject.toml", "uv.lock", *layout.shared_inputs} - {"domains"}
    conftest = _git_output(repo, ["ls-tree", "-z", "--name-only", commit, "--", "tests/conftest.py"])
    if conftest is None:
        return {}
    if conftest:
        shared.add("tests/conftest.py")

    inputs = {}
    for domain in domains:
        pending = [f"domains/{domain}"]
        closure: set[str] = set()
        while pending:
            member = pending.pop()
            if member in closure:
                continue
            if member not in requirements:
                break
            names, workspace_names = requirements[member]
            if workspace_names - members.keys() or (unknown_names and names - members.keys()):
                break
            closure.add(member)
            pending.extend(members[n] for n in (names | workspace_names) if n in members)
        else:
            inputs[domain] = tuple(sorted(shared | closure))
    return inputs


def _discover_workspace_src_roots(
    repo_path: Path | None,
    commit_sha: str,
    workspace_roots: tuple[str, ...] | None = None,
    *,
    preset: PythonMonorepoPreset = DEFAULT_MONOREPO_PRESET,
) -> tuple[str, ...]:
    eff_roots = preset.workspace_roots if workspace_roots is None else workspace_roots
    return _inspect_workspace(repo_path, commit_sha, eff_roots, preset=preset).src_roots


def _member_path(
    path: str,
    kind: str,
    roots: tuple[str, ...],
    *,
    extra_member_prefixes: tuple[tuple[str, str], ...] = (),
) -> bool:
    parts = path.split("/", 3)
    return len(parts) == 4 and parts[2] == kind and (
        parts[0] in roots or (parts[0], parts[1]) in extra_member_prefixes
    )


def _is_pytest_filename(name: str) -> bool:
    return (name.startswith("test_") and name.endswith(".py")) or name.endswith("_test.py")


def _workspace_test_kind(
    path: str,
    roots: tuple[str, ...],
    *,
    extra_member_prefixes: tuple[tuple[str, str], ...] = (),
) -> str | None:
    if not _member_path(path, "tests", roots, extra_member_prefixes=extra_member_prefixes):
        return None
    parts = path.split("/")
    if not _is_pytest_filename(parts[-1]):
        return None
    return "integration" if "integration" in parts[3:-1] else "unit"


def _load_repo_test_index(
    repo_path: Path,
    commit_sha: str,
    workspace_roots: tuple[str, ...] = DEFAULT_WORKSPACE_ROOTS,
    *,
    search_roots: tuple[str, ...] | None = None,
    preset: PythonMonorepoPreset = DEFAULT_MONOREPO_PRESET,
) -> _RepoTestIndex | None:
    if not repo_path.exists() or not commit_sha or commit_sha.startswith("-"):
        return None
    gov_dir = preset.governance_dir.strip("/")
    fe_prefixes = preset.frontend_prefixes
    extra_members = preset.extra_member_prefixes

    if search_roots is None:
        layout = _inspect_workspace(repo_path, commit_sha, workspace_roots, preset=preset)
        fe_search = tuple(fp.rstrip("/") for fp in fe_prefixes if fp)
        search_roots = (
            *preset.legacy_test_roots,
            *layout.member_tests,
            *([gov_dir] if gov_dir else ()),
            *fe_search,
        )
    if not search_roots:
        return None
    lines = _git_paths(repo_path, ["ls-tree", "-r", "--name-only", commit_sha, "--", *search_roots])
    if not lines:
        return None

    legacy_fast_prefixes = tuple(f"{r.rstrip('/')}/" for r in preset.legacy_fast_roots if r)
    legacy_integ_prefixes = tuple(f"{r.rstrip('/')}/" for r in preset.legacy_integration_roots if r)
    gov_prefix = f"{gov_dir}/" if gov_dir else ""
    fe_norm_prefixes = tuple(f"{fp.rstrip('/')}/" for fp in fe_prefixes if fp)

    unit: set[str] = set()
    integ: set[str] = set()
    gov: set[str] = set()
    fe: set[str] = set()
    for p in lines:
        name = PurePosixPath(p).name
        kind = _workspace_test_kind(p, workspace_roots, extra_member_prefixes=extra_members)
        if kind and not (fe_norm_prefixes and p.startswith(fe_norm_prefixes)):
            (integ if kind == "integration" else unit).add(p)
        elif gov_prefix and p.startswith(gov_prefix):
            if _is_pytest_filename(name):
                gov.add(p)
        elif legacy_integ_prefixes and p.startswith(legacy_integ_prefixes):
            if _is_pytest_filename(name):
                integ.add(p)
        elif legacy_fast_prefixes and p.startswith(legacy_fast_prefixes):
            if _is_pytest_filename(name):
                unit.add(p)
        elif fe_norm_prefixes and p.startswith(fe_norm_prefixes):
            if name.endswith((".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx")):
                fe.add(p)
    return _RepoTestIndex(
        unit_tests=frozenset(unit),
        integration_tests=frozenset(integ),
        governance_tests=frozenset(gov),
        frontend_tests=frozenset(fe),
    )


def _full_pytest_targets(
    layout: _WorkspaceLayout,
    index: _RepoTestIndex | None,
    *,
    preset: PythonMonorepoPreset = DEFAULT_MONOREPO_PRESET,
    workspace_roots: tuple[str, ...] | None = None,
) -> tuple[list[str], list[str], dict[str, list[str]]]:
    eff_roots = preset.workspace_roots if workspace_roots is None else workspace_roots
    extra_members = preset.extra_member_prefixes

    def exists(path: str) -> bool:
        return layout.directories is None or path in layout.directories

    integration = [p for p in preset.legacy_integration_roots if exists(p)]
    fast: list[str] = []
    for p in preset.legacy_fast_roots:
        if not exists(p):
            continue
        nested_integ = [ir for ir in integration if ir.startswith(f"{p.rstrip('/')}/")]
        fast.append(p)
        fast.extend(f"--ignore={ir}" for ir in nested_integ)

    domains: dict[str, list[str]] = {}
    if index is None:
        return fast, integration, domains

    unit_roots = {"/".join(p.split("/")[:3]) for p in index.unit_tests}
    integration_dirs: dict[str, set[str]] = {}
    for path in index.integration_tests:
        if not _member_path(path, "tests", eff_roots, extra_member_prefixes=extra_members):
            continue
        parts = path.split("/")
        root = "/".join(parts[:3])
        directory = "/".join(parts[: parts.index("integration", 3) + 1])
        integration_dirs.setdefault(root, set()).add(directory)

    for root in layout.member_tests:
        separate = sorted(integration_dirs.get(root, ()))
        integration.extend(separate)
        if root in fast:
            if not separate:
                continue
            fast.remove(root)
        if root not in unit_roots:
            continue
        targets = [root, *(f"--ignore={d}" for d in separate)]
        if root.startswith("domains/"):
            domains[root.split("/")[1]] = targets
        else:
            fast.extend(targets)
    return fast, integration, domains


def _source_file_to_module(
    path: str,
    workspace_roots: tuple[str, ...] | None = None,
    *,
    preset: PythonMonorepoPreset = DEFAULT_MONOREPO_PRESET,
) -> str | None:
    if not path.endswith(".py"):
        return None
    eff_roots = preset.workspace_roots if workspace_roots is None else workspace_roots
    extra_members = preset.extra_member_prefixes

    # Check longest legacy_src_roots first so e.g. `apps/api/src/` beats `src/`.
    for root in sorted(preset.legacy_src_roots, key=len, reverse=True):
        prefix = f"{root.rstrip('/')}/"
        if root and path.startswith(prefix):
            rel = path[len(prefix) : -3]
            break
    else:
        if _member_path(path, "src", eff_roots, extra_member_prefixes=extra_members):
            rel = path.split("/", 3)[3][:-3]
        elif path.startswith("scripts/"):
            rel = path[:-3]
        else:
            return None
    mod = rel.replace("/", ".")
    if mod.endswith(".__init__"):
        mod = mod[: -len(".__init__")]
    return mod or None


def _subsystem_tokens(
    path: str,
    workspace_roots: tuple[str, ...] | None = None,
    *,
    preset: PythonMonorepoPreset = DEFAULT_MONOREPO_PRESET,
) -> tuple[str, ...]:
    """Extract subsystem directory tokens from a source path for mirror prioritization."""
    eff_roots = preset.workspace_roots if workspace_roots is None else workspace_roots
    extra_members = preset.extra_member_prefixes
    parts = PurePosixPath(path).parts
    tokens: list[str] = []

    sub_prefix = preset.subsystem_package_prefix
    if sub_prefix and len(parts) > len(sub_prefix) and parts[: len(sub_prefix)] == sub_prefix:
        idx = len(sub_prefix)
        tokens.append(parts[idx])
        if len(parts) > idx + 1 and not parts[idx + 1].endswith(".py"):
            tokens.append(parts[idx + 1])
    elif not sub_prefix and len(parts) >= 3 and parts[0] == "src":
        # Generic `src/<pkg>/<subsys>/...` layout: extract `<subsys>` (and nested dir),
        # or `<pkg>` for top-level modules `src/<pkg>/mod.py`.
        if len(parts) >= 4 and not parts[2].endswith(".py"):
            tokens.append(parts[2])
            if len(parts) >= 5 and not parts[3].endswith(".py"):
                tokens.append(parts[3])
        elif not parts[1].endswith(".py"):
            tokens.append(parts[1])
    elif _member_path(path, "src", eff_roots, extra_member_prefixes=extra_members):
        tokens.extend((parts[1], parts[1].replace("-", "_"), *parts[3:-1][:3]))
    elif len(parts) >= 2 and parts[0] == "scripts":
        if not parts[1].endswith(".py"):
            tokens.append(parts[1])
        tokens.append("scripts")
    else:
        for root in sorted(preset.legacy_src_roots, key=len, reverse=True):
            if not root or root == "src":
                continue
            rparts = PurePosixPath(root).parts
            if len(parts) > len(rparts) and parts[: len(rparts)] == rparts:
                tail = parts[len(rparts) : -1]
                tokens.extend(tail[:2])
                break
    return tuple(dict.fromkeys(tokens))


def _grep_paths_in_commit(
    repo_path: Path,
    commit_sha: str,
    patterns: list[str],
    search_roots: tuple[str, ...],
) -> set[str]:
    modules = {m for m in patterns if all(part.isidentifier() for part in m.split("."))}
    if not modules or not search_roots:
        return set()
    args = ["grep", "-l", "-E"]
    for module in sorted(modules):
        for pattern in import_patterns(module):
            args.extend(["-e", pattern])
    args.extend([commit_sha, "--", *search_roots])
    hits = {
        line.split(":", 1)[1]
        for line in _git_paths(repo_path, args)
        if ":" in line and line.endswith(".py")
    }
    return confirm_imports(repo_path, commit_sha, hits, modules)


def _stem_matches(stem: str, candidate: str) -> bool:
    return f"_{stem}_" in f"_{candidate}_"


def _is_member_dir(root: str, workspace_roots: tuple[str, ...], extra_members: tuple[tuple[str, str], ...]) -> bool:
    parts = root.strip("/").split("/")
    return len(parts) >= 3 and (parts[0] in workspace_roots or (parts[0], parts[1]) in extra_members)


def _discover_targets_from_repo(
    repo_path: Path,
    commit_sha: str,
    changed_files: tuple[str, ...],
    *,
    ownership_map: dict[str, list[str]],
    max_unit_tests: int,
    max_integration_tests: int,
    layout: _WorkspaceLayout,
    workspace_roots: tuple[str, ...],
    migration_paths: tuple[str, ...] = (),
    preset: PythonMonorepoPreset = DEFAULT_MONOREPO_PRESET,
    coverage_index_path: str | None = None,
    failure_boost: Collection[str] | None = None,
) -> _DiscoveredTargets:
    """Discover mandatory and heuristic targeted test sets from `repo_path` at `commit_sha`."""
    extra_members = preset.extra_member_prefixes
    gov_dir = preset.governance_dir.strip("/")
    fe_prefixes = tuple(f"{fp.rstrip('/')}/" for fp in preset.frontend_prefixes if fp)

    test_roots = tuple(dict.fromkeys((*preset.legacy_test_roots, *layout.member_tests)))
    source_roots = layout.src_roots
    mirror_roots = test_roots
    member = "/".join(changed_files[0].split("/")[:2]) if changed_files else ""
    if member in layout.members:
        prefix = member + "/"
        if all(p.startswith(prefix) for p in changed_files):
            non_member_legacy = tuple(
                r for r in preset.legacy_test_roots if not _is_member_dir(r, workspace_roots, extra_members)
            )
            mirror_roots = (prefix + "tests", *non_member_legacy)

    # Ownership rules can explicitly request tests outside the inference scope.
    search_roots = [*test_roots, *([gov_dir] if gov_dir else ())]
    if fe_prefixes and any(path.startswith(fe_prefixes) for path in changed_files):
        search_roots.extend(fp.rstrip("/") for fp in fe_prefixes)
    for prefix, tests in ownership_map.items():
        if any(path.startswith(prefix) for path in changed_files):
            search_roots.extend(tests)
    idx = _load_repo_test_index(
        repo_path, commit_sha, workspace_roots, search_roots=tuple(dict.fromkeys(search_roots)), preset=preset,
    )
    if idx is None:
        return _DiscoveredTargets()

    unit_t0: list[str] = []  # directly modified unit/property/member tests (mandatory, uncapped)
    unit_ownership: list[str] = []  # explicit ownership_map hits (mandatory, uncapped)
    unit_t1: list[str] = []  # migration/schema contracts (heuristic priority tier)
    unit_direct_same: list[str] = []  # direct reverse-importers in same subsystem
    unit_direct_cross: list[str] = []  # direct reverse-importers across subsystems
    unit_hop_same: list[str] = []  # 1-hop transitive reverse-importers in same subsystem
    unit_hop_cross: list[str] = []  # 1-hop transitive reverse-importers across subsystems
    unit_stem: list[str] = []  # filename stem mirrors

    integ_t0: list[str] = []
    integ_ownership: list[str] = []
    integ_t1: list[str] = []
    integ_direct_same: list[str] = []
    integ_direct_cross: list[str] = []
    integ_hop_same: list[str] = []
    integ_hop_cross: list[str] = []
    integ_stem: list[str] = []

    reasons: list[str] = []
    full_recommended = False
    changed_source_files: list[str] = []
    subsystems_touched: set[str] = set()

    schema_triggers = tuple(
        dict.fromkeys((*migration_paths, *preset.migration_extra_prefixes, *preset.schema_trigger_paths))
    )
    mig_unit_prefixes = tuple(
        f"{r.rstrip('/')}/migrations/"
        for r in preset.legacy_fast_roots
        if r and not _is_member_dir(r, workspace_roots, extra_members)
    )
    mig_integ_prefixes = tuple(
        f"{r.rstrip('/')}/{sub}/"
        for r in preset.legacy_integration_roots
        if r
        for sub in ("alembic", "migrations")
    )

    for path in dict.fromkeys(changed_files):
        if _member_path(path, "tests", workspace_roots, extra_member_prefixes=extra_members) and path.endswith(
            "/conftest.py"
        ):
            subtree = path.removesuffix("conftest.py")
            unit_t0.extend(p for p in idx.unit_tests if p.startswith(subtree))
            integ_t0.extend(p for p in idx.integration_tests if p.startswith(subtree))
        elif path in idx.unit_tests:
            unit_t0.append(path)
        elif path in idx.integration_tests:
            integ_t0.append(path)
        for prefix, mapped in ownership_map.items():
            if path.startswith(prefix):
                for m in mapped:
                    if m in idx.unit_tests:
                        unit_ownership.append(m)
                    elif m in idx.integration_tests:
                        integ_ownership.append(m)
        if schema_triggers and path.startswith(schema_triggers):
            unit_t1.extend(st for st in preset.schema_unit_tests if st in idx.unit_tests)
            if mig_unit_prefixes:
                mig_units = sorted(p for p in idx.unit_tests if p.startswith(mig_unit_prefixes))
                unit_t1.extend(mig_units[:15])
            if mig_integ_prefixes:
                mig_integs = sorted(p for p in idx.integration_tests if p.startswith(mig_integ_prefixes))
                integ_t1.extend(mig_integs[:10])
        if _source_file_to_module(path, workspace_roots, preset=preset):
            changed_source_files.append(path)

    # Strict tiered reverse-import & mirror discovery: direct > 1-hop > stem mirror
    scope = tuple(r + "/" for r in mirror_roots)
    unit_candidates = {p for p in idx.unit_tests if p.startswith(scope)}
    candidates = unit_candidates.union(p for p in idx.integration_tests if p.startswith(scope))
    known_tests = idx.unit_tests | idx.integration_tests
    hit_counts: Counter[str] = Counter()
    used_count = 0
    index = load_coverage_index(coverage_index_path) if changed_source_files else None
    recent: frozenset[str] | None = frozenset()
    if index and "indexed_commit_sha" in index:
        recent = load_recently_changed_tests(repo_path, index["indexed_commit_sha"], commit_sha, known_tests)

    for src_path in changed_source_files:
        mod = _source_file_to_module(src_path, workspace_roots, preset=preset)
        pats = [mod] if mod else []

        sub_tokens = set(_subsystem_tokens(src_path, workspace_roots, preset=preset))
        stem = PurePosixPath(src_path).stem.lstrip("_")

        covered = None
        if index and recent is not None:
            covered = select_tests_from_coverage_index(
                repo_path, commit_sha, src_path, index, known_tests=known_tests, recently_changed_tests=recent,
            )
        if covered:
            direct_hits, _ = covered
            if recent:
                direct_hits |= _grep_paths_in_commit(repo_path, commit_sha, pats, test_roots) & recent
            used_count += 1
        else:
            subsystems_touched.update(sub_tokens)
            direct_hits = _grep_paths_in_commit(repo_path, commit_sha, pats, test_roots) & known_tests

        hop_hits: set[str] = set()
        # 1-hop helper expansion when a changed private/internal helper has few direct test hits
        if not covered and mod and len(direct_hits) < 5 and not src_path.startswith("scripts/"):
            src_importers = sorted(
                h
                for h in _grep_paths_in_commit(repo_path, commit_sha, pats, source_roots)
                if h != src_path and h.endswith(".py")
            )[:10]
            hop_pats = [
                imod for imp in src_importers if (imod := _source_file_to_module(imp, workspace_roots, preset=preset))
            ]
            if hop_pats:
                hop_hits = _grep_paths_in_commit(repo_path, commit_sha, hop_pats, test_roots) - direct_hits

        stem_hits: set[str] = set()
        # Filename stem mirrors inside the same subsystem
        if not covered and len(stem) >= 4 and stem not in _GENERIC_STEMS:
            for cand in candidates:
                cname = PurePosixPath(cand).stem
                cparts = set(PurePosixPath(cand).parts)
                if _stem_matches(stem, cname) and (not sub_tokens or (sub_tokens & cparts)):
                    stem_hits.add(cand)

        def _is_same_sub(candidate: str) -> bool:
            cparts = set(PurePosixPath(candidate).parts)
            cstem = PurePosixPath(candidate).stem
            return bool(sub_tokens & cparts) or (
                len(stem) >= 4 and stem not in _GENERIC_STEMS and _stem_matches(stem, cstem)
            )

        hit_counts.update(direct_hits | hop_hits)
        for hits, unit_same, unit_cross, integ_same, integ_cross in (
            (direct_hits, unit_direct_same, unit_direct_cross, integ_direct_same, integ_direct_cross),
            (hop_hits, unit_hop_same, unit_hop_cross, integ_hop_same, integ_hop_cross),
        ):
            for h in hits:
                if h in idx.unit_tests:
                    (unit_same if _is_same_sub(h) else unit_cross).append(h)
                elif h in idx.integration_tests:
                    (integ_same if _is_same_sub(h) else integ_cross).append(h)

        for h in stem_hits - direct_hits - hop_hits:
            if h in idx.unit_tests:
                unit_stem.append(h)
            elif h in idx.integration_tests:
                integ_stem.append(h)

    if used_count:
        reasons.append(f"coverage_index_used:{used_count}/{len(changed_source_files)}")

    # Only statically selected sources need a subsystem fallback.
    if subsystems_touched and not any((
        unit_t0, unit_ownership, unit_t1, unit_direct_same, unit_direct_cross, unit_hop_same, unit_hop_cross, unit_stem,
    )):
        fallback_roots = tuple(
            [
                f"{r.rstrip('/')}/{token}/"
                for r in preset.legacy_fast_roots
                if r and not _is_member_dir(r, workspace_roots, extra_members)
                for token in subsystems_touched
            ]
            + [root + "/" for root in layout.member_tests if root.split("/")[1] in subsystems_touched]
        )
        fallback = sorted(p for p in unit_candidates if fallback_roots and p.startswith(fallback_roots))
        if fallback:
            unit_stem.extend(fallback[:max_unit_tests])
            reasons.append(f"subsystem_fallback:{','.join(sorted(subsystems_touched))}")
            if len(fallback) > max_unit_tests:
                full_recommended = True

    unit_merged = merge_tiered_targets(
        unit_t0, unit_ownership, unit_t1, unit_direct_same, unit_direct_cross,
        unit_hop_same, unit_hop_cross, unit_stem, max_unit_tests, "unit",
        hit_counts=hit_counts, failure_boost=failure_boost,
    )
    integ_merged = merge_tiered_targets(
        integ_t0, integ_ownership, integ_t1, integ_direct_same, integ_direct_cross,
        integ_hop_same, integ_hop_cross, integ_stem, max_integration_tests, "integration",
        hit_counts=hit_counts, failure_boost=failure_boost,
    )
    full_recommended = full_recommended or unit_merged.full_recommended or integ_merged.full_recommended
    reasons.extend(unit_merged.reasons)
    reasons.extend(integ_merged.reasons)

    # Core product governance guards + directly edited governance tests that exist at commit_sha
    gov_core = tuple(p for p in preset.core_governance_tests if p in idx.governance_tests)
    gov_changed = tuple(sorted(p for p in changed_files if p in idx.governance_tests))
    gov_targets = tuple(dict.fromkeys((*gov_core, *gov_changed)))

    return _DiscoveredTargets(
        unit_targets=unit_merged.selected,
        integ_targets=integ_merged.selected,
        mandatory_unit_tests=unit_merged.mandatory,
        mandatory_integ_tests=integ_merged.mandatory,
        gov_targets=gov_targets,
        fe_targets=_frontend_test_targets(changed_files, idx, fe_prefixes, preset.frontend_shared_prefixes),
        full_recommended=full_recommended,
        reasons=tuple(reasons),
        index_ok=True,
    )


def _frontend_test_targets(
    changed_files: tuple[str, ...], idx: _RepoTestIndex, fe_prefixes: tuple[str, ...],
    fe_shared_prefixes: tuple[str, ...],
) -> tuple[str, ...]:
    # Targeted frontend tests when only isolated frontend files changed
    fe_changed = [p for p in changed_files if fe_prefixes and p.startswith(fe_prefixes)]
    fe_targets: list[str] = []

    def _strip_fe_prefix(p: str) -> str:
        for fp in fe_prefixes:
            if p.startswith(fp):
                return p[len(fp) :]
        return p

    if fe_changed and not any(
        any(p.startswith(sp) for sp in fe_shared_prefixes) for p in fe_changed
    ):
        all_mapped = True
        for fp in fe_changed:
            if fp in idx.frontend_tests:
                fe_targets.append(_strip_fe_prefix(fp))
                continue
            stem = PurePosixPath(fp).stem
            if len(stem) >= 3 and stem not in _GENERIC_STEMS:
                matches = sorted(
                    _strip_fe_prefix(t)
                    for t in idx.frontend_tests
                    if stem in PurePosixPath(t).name
                )
                if matches:
                    fe_targets.extend(matches)
                    continue
            all_mapped = False
            break
        if not all_mapped:
            fe_targets = []

    return tuple(sorted(set(fe_targets)))


def _docker_pytest_prefix(prefix: list[str]) -> list[str]:
    runner = 0
    if prefix and PurePosixPath(prefix[0]).name == "uv" and prefix[1:2] == ["run"]:
        runner = 2
        while runner < len(prefix) and prefix[runner].startswith("-"):
            runner += 1
    if runner >= len(prefix):
        return prefix
    executable = PurePosixPath(prefix[runner]).name
    if re.fullmatch(r"python(?:\d+(?:\.\d+)?)?", executable) and prefix[runner + 1 : runner + 3] == [
        "-m",
        "pytest",
    ]:
        runner += 2
    elif executable != "pytest":
        return prefix
    if any(arg == "--basetemp" or arg.startswith("--basetemp=") for arg in prefix[runner + 1 :]):
        return prefix
    # Nested pytest sessions clean numbered directories under TMPDIR.
    return [*prefix[: runner + 1], "--basetemp=/dcp-pytest-tmp/basetemp", *prefix[runner + 1 :]]


def _strip_broad_pytest_paths(
    argv: list[str] | tuple[str, ...],
    broad_args: frozenset[str] = DEFAULT_BROAD_PYTEST_PATH_ARGS,
) -> list[str]:
    """Extract the pytest runner + flags prefix by dropping broad default test directory args."""
    return [str(a) for a in argv if str(a) not in broad_args]


_XDIST_MIN_BYTES = 40 * 1024


def _maybe_tune_xdist(
    prefix: list[str],
    target_count: int,
    *,
    repo: Path | None = None,
    commit_sha: str = "",
    targets: Sequence[str] = (),
    integration: bool = False,
) -> list[str]:
    """Avoid worker startup for small targets, retaining parallelism for large files."""
    if integration and not repo:
        return _clamp_integration_xdist(prefix, target_count)
    flags = ("-n", "--numprocesses", "--maxschedchunk") if integration else ("-n",)
    if target_count > (3 if integration else 2) or not any(arg.startswith(flags) for arg in prefix):
        return list(prefix)
    if repo and target_blob_bytes(repo, commit_sha, targets) >= _XDIST_MIN_BYTES:
        return list(prefix)
    out: list[str] = []
    i = 0
    while i < len(prefix):
        arg = prefix[i]
        if arg in flags and i + 1 < len(prefix):
            if integration and arg != "--maxschedchunk" and prefix[i + 1] == "0":
                out.extend((arg, "0"))
            i += 2
            continue
        if (arg.startswith("-n") and len(arg) > 2) or (
            integration and arg.startswith(("--numprocesses=", "--maxschedchunk="))
        ):
            if integration and arg in ("-n0", "--numprocesses=0"):
                out.append(arg)
            i += 1
            continue
        out.append(arg)
        i += 1
    return out


def _clamp_integration_xdist(prefix: list[str], target_count: int) -> list[str]:
    """Retain count-only clamping when no repository is available to measure file sizes."""
    if target_count > 2:
        return list(prefix)

    def _should_clamp(val: str) -> bool:
        v = val.strip().lower()
        if v == "0":
            return False
        if v in ("auto", "logical"):
            return True
        return v.isdigit() and int(v) > 1

    out: list[str] = []
    i = 0
    while i < len(prefix):
        arg = prefix[i]
        if arg in ("-n", "--numprocesses") and i + 1 < len(prefix):
            val = prefix[i + 1]
            out.extend(["-n", "1"] if _should_clamp(val) else [arg, val])
            i += 2
            continue
        if arg.startswith("--numprocesses="):
            val = arg.split("=", 1)[1]
            out.extend(["-n", "1"] if _should_clamp(val) else [arg])
            i += 1
            continue
        if arg.startswith("-n") and len(arg) > 2:
            val = arg[2:]
            out.extend(["-n", "1"] if _should_clamp(val) else [arg])
            i += 1
            continue
        out.append(arg)
        i += 1
    return out


def classify_monorepo_changes(
    changed_files: tuple[str, ...],
    *,
    mode: str = "targeted",
    preset: PythonMonorepoPreset = DEFAULT_MONOREPO_PRESET,
    workspace_roots: tuple[str, ...] | None = None,
    full_triggers: tuple[str, ...] | None = None,
    migration_prefixes: tuple[str, ...] | None = None,
    frontend_prefixes: tuple[str, ...] | None = None,
    workflow_prefixes: tuple[str, ...] | None = None,
    full_governance_prefixes: tuple[str, ...] | None = None,
    ownership_map: dict[str, list[str]] | None = None,
    discovered_unit_tests: tuple[str, ...] = (),
    discovered_integration_tests: tuple[str, ...] = (),
    discovered_mandatory_unit_tests: tuple[str, ...] = (),
    discovered_mandatory_integration_tests: tuple[str, ...] = (),
    discovered_core_governance_tests: tuple[str, ...] | None = None,
    discovered_frontend_tests: tuple[str, ...] = (),
    existing_tests_checked: bool = False,
    extra_full_recommended: bool = False,
    extra_reasons: tuple[str, ...] = (),
) -> SelectionPlan:
    if mode not in ("targeted", "full"):
        raise ValidationError(f"unsupported verify mode: {mode}")

    eff_workspace_roots = preset.workspace_roots if workspace_roots is None else workspace_roots
    eff_full_triggers = preset.full_triggers if full_triggers is None else full_triggers
    eff_migration_prefixes = preset.migration_prefixes if migration_prefixes is None else migration_prefixes
    eff_frontend_prefixes = preset.frontend_prefixes if frontend_prefixes is None else frontend_prefixes
    eff_workflow_prefixes = preset.workflow_prefixes if workflow_prefixes is None else workflow_prefixes
    eff_full_gov_prefixes = (
        preset.full_governance_prefixes if full_governance_prefixes is None else full_governance_prefixes
    )
    eff_core_gov_tests = (
        preset.core_governance_tests
        if discovered_core_governance_tests is None
        else discovered_core_governance_tests
    )
    extra_members = preset.extra_member_prefixes
    has_governance = bool(preset.governance_dir or eff_core_gov_tests or eff_full_gov_prefixes)

    if mode == "full":
        full_lanes: list[str] = ["fast", "integration"]
        if has_governance:
            full_lanes.append("governance")
        if eff_frontend_prefixes:
            full_lanes.append("frontend")
        return SelectionPlan(
            lanes=tuple(full_lanes),
            targeted_tests=(),
            targeted_integration_tests=(),
            targeted_governance_tests=(),
            targeted_frontend_tests=(),
            full_suite=True,
            has_migration=bool(eff_migration_prefixes)
            and any(p.startswith(eff_migration_prefixes) for p in changed_files),
            full_recommended=False,
            reasons=("explicit_full_suite_mode",),
        )

    if not changed_files:
        # Never silently explode into a full suite on empty diff during targeted dev runs.
        return SelectionPlan(
            lanes=("governance",) if has_governance else (),
            targeted_tests=(),
            targeted_integration_tests=(),
            targeted_governance_tests=tuple(eff_core_gov_tests),
            targeted_frontend_tests=(),
            full_suite=False,
            has_migration=False,
            full_recommended=True,
            reasons=("empty_changed_files_bounded_governance", "full_deferred_to_daily"),
        )

    lanes: list[str] = []
    reasons: list[str] = list(extra_reasons)
    targeted_unit: list[str] = list(discovered_unit_tests)
    targeted_integ: list[str] = list(discovered_integration_tests)
    full_recommended = bool(extra_full_recommended)
    has_migration = False
    needs_full_governance = False
    omap = ownership_map or {}

    legacy_fast_prefixes = tuple(f"{r.rstrip('/')}/" for r in preset.legacy_fast_roots if r)
    legacy_integ_prefixes = tuple(f"{r.rstrip('/')}/" for r in preset.legacy_integration_roots if r)
    gov_prefix = f"{preset.governance_dir.strip('/')}/" if preset.governance_dir.strip("/") else ""
    changed_gov_tests: list[str] = []

    for path in changed_files:
        if any(path == t or path.startswith(t) for t in eff_full_triggers):
            full_recommended = True
            reasons.append(f"full_deferred_to_daily:{path}")
        if eff_migration_prefixes and path.startswith(eff_migration_prefixes):
            has_migration = True
            full_recommended = True
            reasons.append(f"migration:{path}")
        if any(path == g or path.startswith(g) for g in eff_full_gov_prefixes):
            needs_full_governance = True
            reasons.append(f"full_governance_trigger:{path}")
        if eff_frontend_prefixes and path.startswith(eff_frontend_prefixes) and "frontend" not in lanes:
            lanes.append("frontend")
            reasons.append("frontend_changed")
        if eff_workflow_prefixes and path.startswith(eff_workflow_prefixes) and "workflow" not in lanes:
            lanes.append("workflow")
            reasons.append("workflow_changed")
        if not existing_tests_checked:
            kind = _workspace_test_kind(path, eff_workspace_roots, extra_member_prefixes=extra_members)
            if kind:
                (targeted_integ if kind == "integration" else targeted_unit).append(path)
            elif gov_prefix and path.startswith(gov_prefix) and path.endswith(".py"):
                if _is_pytest_filename(PurePosixPath(path).name):
                    changed_gov_tests.append(path)
            elif legacy_integ_prefixes and path.startswith(legacy_integ_prefixes) and path.endswith(".py"):
                if _is_pytest_filename(PurePosixPath(path).name):
                    targeted_integ.append(path)
            elif legacy_fast_prefixes and path.startswith(legacy_fast_prefixes) and path.endswith(".py"):
                if _is_pytest_filename(PurePosixPath(path).name):
                    targeted_unit.append(path)
            for prefix, tests in omap.items():
                if path.startswith(prefix):
                    for t in tests:
                        if (
                            (legacy_integ_prefixes and t.startswith(legacy_integ_prefixes))
                            or _workspace_test_kind(
                                t, eff_workspace_roots, extra_member_prefixes=extra_members
                            )
                            == "integration"
                        ):
                            targeted_integ.append(t)
                        else:
                            targeted_unit.append(t)

    unique_unit = tuple(dict.fromkeys(targeted_unit))
    unique_integ = tuple(dict.fromkeys(targeted_integ))
    mandatory_unit = (
        tuple(dict.fromkeys(discovered_mandatory_unit_tests))
        if existing_tests_checked
        else unique_unit
    )
    mandatory_integ = (
        tuple(dict.fromkeys(discovered_mandatory_integration_tests))
        if existing_tests_checked
        else unique_integ
    )

    docs_only = all(
        p.endswith(".md") or (bool(preset.docs_prefixes) and p.startswith(preset.docs_prefixes))
        for p in changed_files
    )
    if docs_only and not (mandatory_unit or mandatory_integ):
        return SelectionPlan(
            lanes=("governance",) if has_governance else (),
            targeted_tests=(),
            targeted_integration_tests=(),
            targeted_governance_tests=() if needs_full_governance else tuple(eff_core_gov_tests),
            targeted_frontend_tests=(),
            full_suite=False,
            has_migration=False,
            full_recommended=full_recommended,
            reasons=tuple(dict.fromkeys(reasons)) or ("docs_only_governance",),
        )

    frontend_only = bool(eff_frontend_prefixes) and all(
        p.startswith(eff_frontend_prefixes) for p in changed_files
    )
    if frontend_only and not (mandatory_unit or mandatory_integ):
        return SelectionPlan(
            lanes=("frontend", "governance") if has_governance else ("frontend",),
            targeted_tests=(),
            targeted_integration_tests=(),
            targeted_governance_tests=() if needs_full_governance else tuple(eff_core_gov_tests),
            targeted_frontend_tests=tuple(discovered_frontend_tests),
            full_suite=False,
            has_migration=False,
            full_recommended=full_recommended,
            reasons=tuple(dict.fromkeys(reasons)) or ("frontend_only_selection",),
        )

    legacy_test_prefixes = tuple(
        dict.fromkeys(("tests/", *legacy_fast_prefixes, *legacy_integ_prefixes))
    )
    has_gov_dir_edit = bool(gov_prefix) and any(p.startswith(gov_prefix) for p in changed_files)
    tests_only = all(
        p.startswith(legacy_test_prefixes)
        or _member_path(p, "tests", eff_workspace_roots, extra_member_prefixes=extra_members)
        for p in changed_files
    ) and not needs_full_governance and not has_gov_dir_edit

    source_hint_prefixes = tuple(
        dict.fromkeys(
            (
                *(f"{r.rstrip('/')}/" for r in preset.legacy_src_roots if r),
                *(f"{a}/{b}/" for a, b in extra_members),
                "scripts/",
                *eff_migration_prefixes,
                *preset.migration_extra_prefixes,
            )
        )
    )

    if unique_unit:
        lanes.insert(0, "fast")
    elif not tests_only and not unique_integ and any(
        (source_hint_prefixes and p.startswith(source_hint_prefixes))
        or _member_path(p, "src", eff_workspace_roots, extra_member_prefixes=extra_members)
        for p in changed_files
    ):
        # No repo index available or no matching tests found — avoid running full suite!
        full_recommended = True
        reasons.append("no_targeted_unit_hits_deferred_to_daily")

    if unique_integ:
        if "integration" not in lanes:
            lanes.append("integration")

    # Pure unit/integration test edits skip governance altogether for fast iteration
    if not tests_only and has_governance and "governance" not in lanes:
        lanes.append("governance")

    if not lanes and has_governance:
        lanes.append("governance")

    gov_targets = () if needs_full_governance else tuple(dict.fromkeys((*eff_core_gov_tests, *changed_gov_tests)))

    return SelectionPlan(
        lanes=tuple(lanes),
        targeted_tests=unique_unit,
        targeted_integration_tests=unique_integ,
        targeted_governance_tests=gov_targets,
        targeted_frontend_tests=tuple(discovered_frontend_tests),
        full_suite=False,
        has_migration=has_migration,
        full_recommended=full_recommended,
        reasons=tuple(dict.fromkeys(reasons)) or ("targeted_source_selection",),
        mandatory_tests=mandatory_unit,
        mandatory_integration_tests=mandatory_integ,
    )


def _derive_fast_full_inputs(preset: PythonMonorepoPreset) -> tuple[str, ...]:
    items: list[str] = []
    member_dirs: set[str] = set()
    for root in preset.legacy_src_roots:
        if not root:
            continue
        parts = root.strip("/").split("/")
        if len(parts) == 3 and parts[2] == "src":
            mdir = f"{parts[0]}/{parts[1]}"
            member_dirs.add(mdir)
            items.append(mdir)
        else:
            items.append(root.rstrip("/"))
    for root in preset.legacy_fast_roots:
        if not root:
            continue
        clean = root.rstrip("/")
        if any(clean == md or clean.startswith(md + "/") for md in member_dirs):
            continue
        items.append(clean)
    items.extend(("pyproject.toml", "uv.lock"))
    return tuple(dict.fromkeys(items))


def _derive_migration_input_roots(preset: PythonMonorepoPreset) -> tuple[str, ...]:
    extra = tuple(p.rstrip("/") for p in preset.migration_extra_prefixes if p)
    migs = tuple(
        p.rstrip("/")
        for p in preset.migration_prefixes
        if p and not any(p.rstrip("/") == e or p.startswith(e + "/") for e in extra)
    )
    return tuple(dict.fromkeys((*extra, *migs)))


def _derive_governance_inputs(preset: PythonMonorepoPreset) -> tuple[str, ...]:
    if preset.governance_input_paths:
        return preset.governance_input_paths
    items: list[str] = []
    if preset.governance_dir:
        items.append(preset.governance_dir.rstrip("/"))
    for p in preset.full_governance_prefixes:
        clean = p.rstrip("/")
        if clean and clean not in (".github/workflows",):
            items.append(clean)
    for r in preset.legacy_src_roots:
        if r:
            items.append(r.rstrip("/"))
    items.append("pyproject.toml")
    return tuple(dict.fromkeys(items))


def _compute_lane_inputs(
    eff: PythonMonorepoPreset,
    plan: SelectionPlan,
    layout: _WorkspaceLayout,
    changed_files: tuple[str, ...],
    *,
    repo: Path | None = None,
    commit_sha: str = "",
    ownership_map: dict[str, list[str]] | None = None,
    shards: dict[str, Shards],
    source_graph: WorkspaceSourceGraph | None = None,
    pg_integration_tests: Sequence[str],
    nopg_integration_tests: Sequence[str] = (),
) -> dict[str, tuple[str, ...]]:
    """Compute deterministic per-lane cache input paths for full and targeted runs."""
    mig_input_roots = _derive_migration_input_roots(eff)
    top_src_inputs = tuple(r.rstrip("/") for r in eff.legacy_src_roots if r and "/" not in r)
    test_roots = tuple(dict.fromkeys(("tests", *eff.legacy_test_roots, *layout.member_tests)))
    omap = ownership_map or {}

    def with_shared(paths: Sequence[str]) -> tuple[str, ...]:
        return tuple(dict.fromkeys((*paths, *layout.shared_inputs)))

    out: dict[str, tuple[str, ...]] = {}
    if plan.full_suite:
        out["fast"] = with_shared(_derive_fast_full_inputs(eff))
        out["integration"] = with_shared(
            (*top_src_inputs, *mig_input_roots, *eff.legacy_integration_roots, "pyproject.toml", "uv.lock")
        )
    else:
        graph = source_graph
        if graph is None and (plan.targeted_tests or plan.targeted_integration_tests):
            graph = inspect_workspace_source_graph(
                repo,
                commit_sha,
                layout_members=layout.members,
                layout_directories=layout.directories,
                workspace_roots=eff.workspace_roots,
                legacy_src_roots=eff.legacy_src_roots,
                legacy_test_roots=eff.legacy_test_roots,
                frontend_prefixes=eff.frontend_prefixes,
                docs_prefixes=eff.docs_prefixes,
            )

        selected_tests = frozenset((*plan.targeted_tests, *plan.targeted_integration_tests))

        def _targeted(
            tests: Sequence[str],
            *,
            extra: Sequence[str] = (),
            extra_scan_dirs: Sequence[str] = (),
            scoped: bool = False,
        ) -> tuple[str, ...]:
            return compute_targeted_lane_inputs(
                repo,
                commit_sha,
                tests=tests,
                changed_files=changed_files,
                test_roots=test_roots,
                layout_shared_inputs=layout.shared_inputs,
                legacy_src_roots=eff.legacy_src_roots,
                frontend_prefixes=eff.frontend_prefixes,
                graph=graph,
                extra=extra,
                extra_scan_dirs=extra_scan_dirs,
                ownership_map=omap,
                scope_changed_files_to_tests=scoped,
                sibling_tests=selected_tests.difference(tests) if scoped else frozenset(),
            )

        for family, tests in (("fast", plan.targeted_tests), ("integration", pg_integration_tests)):
            for name, targets in shards.get(family, ((family, tests),)):
                out[name] = _targeted(
                    targets,
                    extra=(*mig_input_roots, "tests/integration/conftest.py") if family == "integration" else (),
                    extra_scan_dirs=mig_input_roots if family == "integration" else (),
                    scoped=family in shards,
                ) if targets else ()
        if nopg_integration_tests:
            out["integration-nopg"] = _targeted(nopg_integration_tests)

    if not plan.full_suite and plan.targeted_governance_tests and eff.core_governance_input_paths:
        extra_gov = tuple(t for t in plan.targeted_governance_tests if t not in eff.core_governance_tests)
        extra_gov_deps: tuple[str, ...] = ()
        if extra_gov and repo is not None:
            deps = collect_test_cache_inputs(
                repo, commit_sha, extra_gov, test_roots=test_roots, require_complete=False,
            )
            if deps:
                extra_gov_deps = deps
        gov_inputs = tuple(dict.fromkeys((*eff.core_governance_input_paths, *plan.targeted_governance_tests, *extra_gov_deps)))
    else:
        gov_inputs = _derive_governance_inputs(eff)
        if not plan.full_suite and not eff.governance_input_paths and plan.targeted_governance_tests:
            deps = collect_test_cache_inputs(
                repo, commit_sha, plan.targeted_governance_tests, test_roots=test_roots, require_complete=True,
            )
            gov_inputs = () if deps is None else with_shared((*gov_inputs, *deps))
        else:
            gov_inputs = with_shared(gov_inputs)
    fe_inputs: tuple[str, ...] = tuple(dict.fromkeys(p.rstrip("/") for p in eff.frontend_prefixes if p))
    wf_inputs: tuple[str, ...] = tuple(dict.fromkeys(p.rstrip("/") for p in eff.workflow_prefixes if p))
    out["frontend"] = fe_inputs
    out["governance"] = gov_inputs
    out["workflow"] = wf_inputs
    return out


def _selection_plan(
    repo: Path | None, commit_sha: str, changed_files: tuple[str, ...], mode: str,
    vcfg: dict[str, Any], eff: PythonMonorepoPreset, layout: _WorkspaceLayout,
    omap: dict[str, list[str]], failure_boost: Collection[str] | None,
) -> SelectionPlan:
    discovered = _DiscoveredTargets()
    if mode == "targeted" and repo and changed_files:
        discovered = _discover_targets_from_repo(
            repo, commit_sha, changed_files, ownership_map=omap,
            max_unit_tests=int(vcfg.get("max_targeted_unit_tests", 60)),
            max_integration_tests=int(vcfg.get("max_targeted_integration_tests", 20)),
            migration_paths=eff.migration_prefixes, workspace_roots=eff.workspace_roots,
            layout=layout, preset=eff, coverage_index_path=vcfg.get("coverage_index_path"),
            failure_boost=failure_boost,
        )
    return classify_monorepo_changes(
        changed_files, mode=mode, preset=eff, ownership_map=omap,
        discovered_unit_tests=discovered.unit_targets,
        discovered_integration_tests=discovered.integ_targets,
        discovered_mandatory_unit_tests=discovered.mandatory_unit_tests,
        discovered_mandatory_integration_tests=discovered.mandatory_integ_tests,
        discovered_core_governance_tests=discovered.gov_targets or eff.core_governance_tests,
        discovered_frontend_tests=discovered.fe_targets,
        existing_tests_checked=discovered.index_ok,
        extra_full_recommended=discovered.full_recommended,
        extra_reasons=discovered.reasons,
    )


class PythonMonorepoVerifyProvider:
    """Generic Python monorepo VerifyProvider parameterized by `PythonMonorepoPreset` + `[verify]` config."""
    default_executor = "docker_host"
    def __init__(self, preset: PythonMonorepoPreset = DEFAULT_MONOREPO_PRESET) -> None:
        self.preset = preset

    def global_trigger_paths(self, spec: ProjectSpec) -> tuple[str, ...]:
        eff = resolve_preset(self.preset, spec.config)
        return (
            *eff.full_triggers,
            *eff.migration_prefixes,
            *eff.migration_extra_prefixes,
            *eff.schema_trigger_paths,
            *eff.full_governance_prefixes,
        )

    def build_run_spec(
        self,
        spec: ProjectSpec,
        *,
        aggregate_key: str,
        commit_sha: str,
        changed_files: tuple[str, ...],
        source_repo_path: str | None = None,
        mode: str = "targeted",
        file_timings: FileTimings | None = None,
        failure_boost: Collection[str] | None = None,
    ) -> RunSpec:
        if mode not in ("targeted", "full"):
            raise ValidationError(f"unsupported verify mode: {mode}")

        vcfg: dict[str, Any] = spec.config.get("verify", {}) if isinstance(spec.config, dict) else {}
        validate_verify(vcfg, generic=False)
        eff = resolve_preset(self.preset, spec.config if isinstance(spec.config, dict) else {})
        repo_str = source_repo_path or vcfg.get("repo_path")
        repo = Path(repo_str) if repo_str else None
        layout = _inspect_workspace(repo, commit_sha, eff.workspace_roots, preset=eff)
        omap = dict(vcfg.get("ownership_map", {}))
        plan = _selection_plan(
            repo, commit_sha, changed_files, mode, vcfg, eff, layout, omap,
            active_failure_boost.get() if failure_boost is None else failure_boost,
        )

        raw_lane_cmds: dict[str, list[str]] = {
            str(k): [str(a) for a in v] for k, v in dict(vcfg.get("lane_commands", {})).items()
        }
        broad_args = eff.effective_broad_pytest_path_args

        def _pytest_prefix(lane: str, default_prefix: list[str], *, full_suite: bool = False) -> list[str]:
            explicit_key = (
                "pytest_integration_argv"
                if lane == "integration"
                else ("pytest_governance_argv" if lane == "governance" else "pytest_argv")
            )
            if full_suite:
                full_key = f"full_{explicit_key}"
                if vcfg.get(full_key):
                    return [str(a) for a in vcfg[full_key]]
            if vcfg.get(explicit_key):
                return [str(a) for a in vcfg[explicit_key]]
            if vcfg.get("pytest_argv"):
                return [str(a) for a in vcfg["pytest_argv"]]
            if lane in raw_lane_cmds:
                return _strip_broad_pytest_paths(raw_lane_cmds[lane], broad_args)
            return list(default_prefix)

        default_pytest = ["uv", "run", "--no-sync", "pytest", "-q"]
        fast_prefix = _pytest_prefix("fast", default_pytest, full_suite=plan.full_suite)
        integ_prefix = _pytest_prefix("integration", default_pytest, full_suite=plan.full_suite)
        gov_prefix = _pytest_prefix("governance", default_pytest, full_suite=plan.full_suite)

        executor = verify_executor(vcfg, default=self.default_executor)
        if executor == "docker_host":
            fast_prefix = _docker_pytest_prefix(fast_prefix)
            integ_prefix = _docker_pytest_prefix(integ_prefix)
            gov_prefix = _docker_pytest_prefix(gov_prefix)

        def targeted_pytest(prefix: list[str], targets: tuple[str, ...], *, integration: bool = False) -> list[str]:
            tuned = _maybe_tune_xdist(
                prefix, len(targets), repo=repo, commit_sha=commit_sha, targets=targets, integration=integration,
            )
            return [*tuned, *targets]

        gov_dir = eff.governance_dir
        gov_dir_available = bool(gov_dir) and (layout.directories is None or gov_dir in layout.directories)
        domain_targets: dict[str, list[str]] = {}
        if plan.full_suite:
            index = (
                _load_repo_test_index(
                    repo, commit_sha, eff.workspace_roots, search_roots=layout.member_tests, preset=eff,
                )
                if repo and layout.member_tests
                else None
            )
            fast, integration, domain_targets = _full_pytest_targets(
                layout, index, preset=eff, workspace_roots=eff.workspace_roots
            )
            fast_cmd = [*fast_prefix, *fast] if fast else []
            integ_cmd = [*integ_prefix, *integration] if integration else []
            gov_cmd = [*gov_prefix, gov_dir] if gov_dir_available else []
            fe_cmd = (
                list(vcfg.get("frontend_argv") or raw_lane_cmds.get("frontend") or ["npm", "test", "--", "--run"])
                if eff.frontend_prefixes
                else []
            )
            if (
                fe_cmd
                and repo
                and layout.directories is not None
                and not any(
                    _git_output(repo, ["cat-file", "-t", f"{commit_sha}:{prefix.rstrip('/')}"]) == "tree\n"
                    for prefix in eff.frontend_prefixes
                    if prefix
                )
            ):
                fe_cmd = []
        else:
            fast_cmd, integ_cmd = [], []
            gov_cmd = (
                targeted_pytest(gov_prefix, plan.targeted_governance_tests)
                if plan.targeted_governance_tests
                else ([*gov_prefix, gov_dir] if gov_dir_available else [])
            )
            fe_cmd = (
                ["npx", "vitest", "run", *plan.targeted_frontend_tests]
                if plan.targeted_frontend_tests
                else list(
                    vcfg.get("frontend_argv")
                    or raw_lane_cmds.get("frontend")
                    or ["npm", "test", "--", "--run"]
                )
            )

        pg_integ_tests: tuple[str, ...] | None = None
        nopg_integ_tests: tuple[str, ...] = ()
        nopg_cmd: list[str] = []
        split_reasons: list[str] = []
        if not plan.full_suite and eff.split_non_pg_integration and plan.targeted_integration_tests:
            pg_integ_tests, nopg_integ_tests, nopg_cmd, split_reasons = plan_integration_nopg_split(
                repo=repo, commit_sha=commit_sha, targeted_integration_tests=plan.targeted_integration_tests,
                markers=eff.pg_integration_markers,
                test_roots=tuple(dict.fromkeys(("tests", *eff.legacy_test_roots, *layout.member_tests))),
                pg_url_env=eff.pg_url_env,
                migration_prefixes=(*eff.migration_prefixes, *eff.migration_extra_prefixes),
                vcfg=vcfg, raw_lane_cmds=raw_lane_cmds, broad_args=broad_args, executor=executor,
                fast_prefix=fast_prefix, targeted_pytest=targeted_pytest,
                strip_broad=_strip_broad_pytest_paths, docker_prefix=_docker_pytest_prefix,
            )
        integ_targets = plan.targeted_integration_tests if pg_integ_tests is None else pg_integ_tests

        lane_cmds: dict[str, list[str]] = {
            "fast": fast_cmd,
            "integration": integ_cmd,
            "integration-nopg": nopg_cmd,
            "frontend": fe_cmd,
            "governance": gov_cmd,
            "workflow": list(raw_lane_cmds.get("workflow") or ["actionlint"]),
        }
        lane_images: dict[str, str] = dict(vcfg.get("lane_images", {}))
        default_timeout = (
            float(vcfg.get("full_timeout_seconds", 5400.0))
            if plan.full_suite
            else float(vcfg.get("timeout_seconds", 600.0))
        )
        raw_lane_timeouts = vcfg.get("full_lane_timeouts" if plan.full_suite else "lane_timeouts") or {}
        lane_timeouts: dict[str, float] = (
            {str(k): float(v) for k, v in raw_lane_timeouts.items() if v is not None}
            if isinstance(raw_lane_timeouts, dict)
            else {}
        )
        base_lane_res = vcfg.get("lane_resources") if isinstance(vcfg.get("lane_resources"), dict) else {}
        mode_lane_res = (
            vcfg.get("full_lane_resources")
            if plan.full_suite and isinstance(vcfg.get("full_lane_resources"), dict)
            else {}
        )

        lanes = list(plan.lanes)
        if nopg_integ_tests and "integration" in lanes:
            integ_idx = lanes.index("integration")
            replacement = ["integration-nopg", "integration"] if pg_integ_tests else ["integration-nopg"]
            lanes[integ_idx : integ_idx + 1] = replacement
        shard_reasons: list[str] = []
        shards: dict[str, Shards] = {}
        if not plan.full_suite:
            shards = plan_targeted_shards(
                lanes, config=vcfg, fast_tests=plan.targeted_tests, integration_tests=integ_targets,
                layout_members=layout.members, legacy_fast_roots=eff.legacy_fast_roots, file_timings=file_timings,
                read_sizes=lambda paths: read_git_blob_sizes(repo, commit_sha, paths),
            )
            for family, prefix, tests in (
                ("fast", fast_prefix, plan.targeted_tests),
                ("integration", integ_prefix, integ_targets),
            ):
                if family not in lanes or not tests:
                    continue
                if family in shards:
                    idx = lanes.index(family)
                    lanes[idx : idx + 1] = [name for name, _ in shards[family]]
                    shard_reasons.append(f"targeted_{family}_sharded:{len(shards[family])}:{len(tests)}")
                for name, targets in shards.get(family, ((family, tests),)):
                    lane_cmds[name] = targeted_pytest(prefix, targets, integration=family == "integration")

        # Input paths for Git tree-SHA `lane_cache` reuse!
        lane_inputs = _compute_lane_inputs(
            eff, plan, layout, changed_files, repo=repo, commit_sha=commit_sha,
            ownership_map=omap, shards=shards, pg_integration_tests=integ_targets,
            nopg_integration_tests=nopg_integ_tests,
        )

        domain_inputs = (
            _domain_cache_inputs(repo, commit_sha, layout, domain_targets, preset=eff)
            if repo and domain_targets
            else {}
        )
        for domain, targets in domain_targets.items():
            name = f"fast-domain-{domain}"
            lanes.append(name)
            lane_cmds[name] = [*fast_prefix, *targets]
            lane_inputs[name] = domain_inputs.get(domain, ())

        fail_fast = bool(vcfg.get("fail_fast", not plan.full_suite))
        raw_lane_stages = vcfg.get("lane_stages") if isinstance(vcfg.get("lane_stages"), dict) else {}
        extra = select_commands(vcfg, changed_files, mode)
        lint_cmd = None if any(c.name == "lint" for c in extra) else build_incremental_lint_command(
            lint_argv=eff.incremental_lint_argv, repo_path=repo, commit_sha=commit_sha,
            changed_files=changed_files, vcfg=vcfg, default_timeout=default_timeout,
            lane_timeouts=lane_timeouts, lane_images=lane_images, base_lane_res=base_lane_res,
            mode_lane_res=mode_lane_res, raw_lane_stages=raw_lane_stages,
        )
        pythonpath = ":".join([*(f"/workspace/{path}" for path in layout.src_roots if path), "/workspace"])
        commands = assemble_monorepo_commands(
            lanes=lanes, lane_cmds=lane_cmds, lane_inputs=lane_inputs, lane_images=lane_images,
            lane_timeouts=lane_timeouts, default_timeout=default_timeout, base_lane_res=base_lane_res,
            mode_lane_res=mode_lane_res, raw_lane_stages=raw_lane_stages, fail_fast=fail_fast,
            executor=executor, pythonpath=pythonpath, frontend_cwd=eff.frontend_cwd,
            pg_url_env=eff.pg_url_env, pg_url_scheme=eff.pg_url_scheme,
            default_tmpfs_size=vcfg.get("tmpfs_size"), lint_cmd=lint_cmd,
        )
        commands.extend(extra)
        lint_reasons = ["incremental_lint"] if lint_cmd is not None else []
        reasons = [*plan.reasons, *split_reasons, *shard_reasons, *lint_reasons, *(f"selected:{command.name}" for command in extra)]
        require_selected_commands(commands, vcfg, executor=executor, changed_files=changed_files, mode=mode)
        return RunSpec(
            project_id=spec.project_id,
            aggregate_key=aggregate_key,
            commit_sha=commit_sha,
            executor=executor,
            commands=tuple(commands),
            source_repo_path=str(repo_str) if repo_str else None,
            shared_cache_key=eff.default_shared_cache_key,
            docker_image=eff.default_docker_image,
            fail_fast=fail_fast,
            reasons=tuple(reasons),
        )


__all__ = [
    "DEFAULT_BROAD_PYTEST_PATH_ARGS",
    "DEFAULT_DOCS_PREFIXES",
    "DEFAULT_FULL_TRIGGERS",
    "DEFAULT_LEGACY_FAST_ROOTS",
    "DEFAULT_LEGACY_INTEGRATION_ROOTS",
    "DEFAULT_LEGACY_SRC_ROOTS",
    "DEFAULT_MONOREPO_PRESET",
    "DEFAULT_PG_INTEGRATION_MARKERS",
    "DEFAULT_WORKFLOW_PREFIXES",
    "DEFAULT_WORKSPACE_ROOTS",
    "PythonMonorepoPreset",
    "PythonMonorepoVerifyProvider",
    "SelectionPlan",
    "classify_monorepo_changes",
    "inspect_python_wiring_in_git",
    "migration_prefixes",
    "resolve_preset",
]
