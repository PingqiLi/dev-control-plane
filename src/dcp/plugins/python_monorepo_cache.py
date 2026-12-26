"""Sound workspace-scoped lane cache inputs & deterministic targeted-fast sharding.

Cohesive helper module extracted from `dcp.plugins.python_monorepo`:
- Builds a batched workspace source & manifest graph (`WorkspaceSourceGraph`) directly
  from Git at `commit_sha` (no checkout required).
- Computes sound, fail-closed `input_paths` for targeted `fast`, `fast-shard-*`,
  `fast-domain-*`, and `integration` lanes by combining:
    1. Complete AST test/conftest/helper analysis (`require_complete=True`),
    2. Direct member/legacy-root ownership of selected tests, helpers, and imports,
    3. Transitive `pyproject.toml` workspace dependency closure, and
    4. Cross-member static source import scanning inside included source trees,
  while excluding unrelated sibling workspace domains and frontend trees.
- Deterministically partitions heavy targeted `fast` lanes into balanced, cache-friendly
  shards (`fast-domain-<member>` or `fast-shard-1..N`) when opted in via
  `verify.targeted_fast_shard_threshold`.
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache, wraps
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any

from .python_test_inputs import _batch_read_git_blobs, _parse_static_import_call, analyze_test_cache_inputs

_PROJECT_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
_GREP_CHUNK_SIZE = 48


def _is_frontend_dir(path: str, frontend_prefixes: tuple[str, ...]) -> bool:
    if not frontend_prefixes:
        return False
    norm = path.rstrip("/") + "/"
    return any(norm.startswith(fp.rstrip("/") + "/") for fp in frontend_prefixes if fp)


def _normalized_name(name: str) -> str:
    if not re.fullmatch(_PROJECT_NAME, name):
        raise ValueError("invalid project name")
    return re.sub(r"[-_.]+", "-", name).lower()


def _member_dependencies(manifest: dict[str, Any]) -> tuple[set[str], set[str]]:
    project = manifest["project"]
    if project.get("dynamic"):
        raise ValueError("dynamic project metadata")
    uv = manifest.get("tool", {}).get("uv", {})
    groups = [
        project.get("dependencies", []),
        *project.get("optional-dependencies", {}).values(),
        *manifest.get("dependency-groups", {}).values(),
        uv.get("dev-dependencies", []),
        manifest.get("build-system", {}).get("requires", []),
    ]
    names: set[str] = set()
    for group in groups:
        if not isinstance(group, list):
            raise ValueError("invalid dependency list")
        for requirement in group:
            # Include extras and marked dependencies unconditionally. Direct URL
            # or path requirements need resolution beyond the project-name map.
            match = re.fullmatch(
                rf"\s*({_PROJECT_NAME})(?:\s*\[[^\]]+\])?"
                r"(?:\s*[<>=!~(][^@;]*)?(?:\s*;.+)?\s*",
                requirement,
            )
            if not match:
                raise ValueError("unsupported requirement")
            names.add(_normalized_name(match[1]))
    workspace_names = set()
    for name, source in uv.get("sources", {}).items():
        if not isinstance(source, dict) or source.get("workspace") is not True:
            raise ValueError("unsupported dependency source")
        workspace_names.add(_normalized_name(name))
    return names, workspace_names


def _run_git_raw(
    repo_path: Path,
    args: Sequence[str],
    *,
    timeout: float = 15.0,
) -> tuple[int, bytes] | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.returncode, proc.stdout


def _parse_ls_tree_entries(payload: bytes) -> list[tuple[str, str]]:
    """Parse `git ls-tree -z` records into `(object_type, rel_path)` pairs."""
    out: list[tuple[str, str]] = []
    for raw_record in payload.split(b"\0"):
        if not raw_record:
            continue
        meta, sep, raw_path = raw_record.partition(b"\t")
        if not sep:
            continue
        meta_parts = meta.decode("utf-8", errors="replace").split(" ")
        if len(meta_parts) < 3:
            continue
        obj_type = meta_parts[1]
        rel_path = raw_path.decode("utf-8", errors="surrogateescape")
        out.append((obj_type, rel_path))
    return out


def _list_tree_entries(
    repo_path: Path,
    commit_sha: str,
    dirs: Sequence[str] = (),
) -> list[tuple[str, str]] | None:
    args = ["ls-tree", "-z", commit_sha]
    if dirs:
        args.append("--")
        args.extend(f"{d.rstrip('/')}/" for d in dict.fromkeys(dirs) if d and d.strip("/"))
    res = _run_git_raw(repo_path, args)
    if res is None or res[0] != 0:
        return None
    return _parse_ls_tree_entries(res[1])


@dataclass(frozen=True)
class WorkspaceSourceGraph:
    """Batched workspace member, package-ownership, and dependency manifest graph."""

    python_members: tuple[str, ...]
    member_src_roots: Mapping[str, str]
    member_non_test_entries: Mapping[str, tuple[str, ...]]
    legacy_non_member_src_roots: tuple[str, ...]
    top_level_owners: Mapping[str, frozenset[str]]
    members_by_dist: Mapping[str, str]
    member_deps: Mapping[str, tuple[frozenset[str], frozenset[str]]]
    members_with_manifest: frozenset[str]
    broken_manifest_members: frozenset[str]
    unknown_dist_members: frozenset[str]
    ambiguous_dist_names: bool
    unmapped_python_members: frozenset[str]
    git_ok: bool
    unknown_by_name: Mapping[str, frozenset[str]]
    docs_prefixes: tuple[str, ...] = ()
    test_root_tops: frozenset[str] = frozenset({"tests"})


def _unknown_candidates(
    members: set[str], packages: dict[str, set[str]],
) -> dict[str, frozenset[str]]:
    candidates: dict[str, set[str]] = {}
    for member in members:
        name = PurePosixPath(member).name
        if re.fullmatch(_PROJECT_NAME, name):
            candidates.setdefault(_normalized_name(name), set()).add(member)
    for package, owners in packages.items():
        unnamed = members & owners
        if unnamed and re.fullmatch(_PROJECT_NAME, package):
            candidates.setdefault(_normalized_name(package), set()).update(unnamed)
    return {name: frozenset(matches) for name, matches in candidates.items()}


def _cache_snapshot(maxsize: int):
    """Cache successful inspections only for immutable Git object IDs."""
    class ReadFailed(Exception):
        pass

    def decorate(inspect):
        @lru_cache(maxsize=maxsize)
        def cached(*args, **kwargs):
            result = inspect(*args, **kwargs)
            if result is None or (isinstance(result, WorkspaceSourceGraph) and not result.git_ok):
                raise ReadFailed(result)
            return result

        @wraps(inspect)
        def read(repo_path, commit_sha, *args, **kwargs):
            if not repo_path or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", commit_sha or ""):
                return inspect(repo_path, commit_sha, *args, **kwargs)
            try:
                return cached(repo_path.resolve(), commit_sha, *args, **kwargs)
            except ReadFailed as failure:
                return failure.args[0]

        return read
    return decorate


def _record_python_child(
    top_level_map: dict[str, set[str]],
    obj_type: str,
    name: str,
    owner: str,
) -> bool:
    if obj_type == "tree":
        if name.isidentifier() and name not in ("__pycache__", "tests"):
            top_level_map.setdefault(name, set()).add(owner)
            return True
    elif obj_type == "blob" and name.endswith(".py"):
        stem = name[:-3]
        if stem.isidentifier() and stem != "__init__":
            top_level_map.setdefault(stem, set()).add(owner)
            return True
    return False


@_cache_snapshot(maxsize=32)
def inspect_workspace_source_graph(
    repo_path: Path | None,
    commit_sha: str,
    *,
    layout_members: tuple[str, ...],
    layout_directories: frozenset[str] | None,
    workspace_roots: tuple[str, ...],
    legacy_src_roots: tuple[str, ...],
    legacy_test_roots: tuple[str, ...],
    frontend_prefixes: tuple[str, ...],
    docs_prefixes: tuple[str, ...],
) -> WorkspaceSourceGraph:
    """Inspect Python workspace members, top-level package ownership, and pyproject manifests."""
    empty_failed = WorkspaceSourceGraph(
        python_members=(),
        member_src_roots={},
        member_non_test_entries={},
        legacy_non_member_src_roots=(),
        top_level_owners={},
        members_by_dist={},
        member_deps={},
        members_with_manifest=frozenset(),
        broken_manifest_members=frozenset(),
        unknown_dist_members=frozenset(),
        ambiguous_dist_names=False,
        unmapped_python_members=frozenset(),
        git_ok=False,
        unknown_by_name={},
    )
    if not repo_path or not repo_path.exists() or not commit_sha or commit_sha.startswith("-"):
        return empty_failed

    candidate_members = tuple(
        m for m in layout_members if not _is_frontend_dir(m, frontend_prefixes)
    )
    known_dirs = layout_directories or frozenset()
    candidate_src_roots: dict[str, str] = {
        m: f"{m}/src" for m in candidate_members if f"{m}/src" in known_dirs
    }
    legacy_non_member = tuple(
        dict.fromkeys(
            r.strip("/")
            for r in legacy_src_roots
            if r
            and r.strip("/")
            and not any(
                r.strip("/") == m or r.strip("/").startswith(m + "/")
                for m in candidate_members
            )
            and (layout_directories is None or r.strip("/") in known_dirs)
        )
    )

    root_entries = _list_tree_entries(repo_path, commit_sha)
    if root_entries is None:
        return empty_failed

    dirs_to_list = tuple(
        dict.fromkeys((*candidate_members, *candidate_src_roots.values(), *legacy_non_member))
    )
    sub_entries = _list_tree_entries(repo_path, commit_sha, dirs_to_list) if dirs_to_list else []
    if sub_entries is None:
        return empty_failed

    children_by_parent: dict[str, list[tuple[str, str, str]]] = {}
    for obj_type, rel_path in sub_entries:
        parent = PurePosixPath(rel_path).parent.as_posix()
        name = PurePosixPath(rel_path).name
        children_by_parent.setdefault(parent, []).append((obj_type, name, rel_path))

    # Read only existing member manifests in a single `git cat-file --batch` call,
    # failing closed if any existing manifest cannot be read.
    existing_manifests = [
        f"{m}/pyproject.toml"
        for m in candidate_members
        if any(
            otype == "blob" and cname == "pyproject.toml"
            for otype, cname, _ in children_by_parent.get(m, [])
        )
    ]
    manifest_blobs = _batch_read_git_blobs(repo_path, commit_sha, existing_manifests) if existing_manifests else {}
    if len(manifest_blobs) != len(existing_manifests):
        return empty_failed

    python_members: list[str] = []
    member_src_roots: dict[str, str] = {}
    member_non_test_entries: dict[str, tuple[str, ...]] = {}
    top_level_map: dict[str, set[str]] = {}
    members_by_dist: dict[str, str] = {}
    member_deps: dict[str, tuple[frozenset[str], frozenset[str]]] = {}
    members_with_manifest: set[str] = set()
    broken_manifest_members: set[str] = set()
    unknown_dist_members: set[str] = set()
    unmapped_python_members: set[str] = set()
    ambiguous_dist_names = False

    for member in candidate_members:
        direct_children = children_by_parent.get(member, [])
        has_src = member in candidate_src_roots
        has_tests = f"{member}/tests" in known_dirs
        manifest_raw = manifest_blobs.get(f"{member}/pyproject.toml")
        has_py_direct = any(
            (otype == "blob" and cname.endswith(".py"))
            for otype, cname, _ in direct_children
        )
        # Skip non-Python directories (e.g. infra/docs dirs under apps/) that have no
        # src/, tests/, pyproject.toml, or Python modules.
        if not (has_src or has_tests or manifest_raw is not None or has_py_direct):
            continue

        python_members.append(member)
        mapped_any_pkg = False

        if has_src:
            src_root = candidate_src_roots[member]
            member_src_roots[member] = src_root
            for otype, cname, _ in children_by_parent.get(src_root, []):
                if _record_python_child(top_level_map, otype, cname, member):
                    mapped_any_pkg = True
            non_test = [
                rel for _, cname, rel in direct_children if cname != "tests"
            ]
            for required_entry in (src_root, f"{member}/pyproject.toml"):
                if required_entry not in non_test:
                    non_test.append(required_entry)
            member_non_test_entries[member] = tuple(sorted(set(non_test)))
        else:
            for otype, cname, _ in direct_children:
                if _record_python_child(top_level_map, otype, cname, member):
                    mapped_any_pkg = True
            member_non_test_entries[member] = (member,)

        if manifest_raw is not None:
            members_with_manifest.add(member)
            try:
                manifest = tomllib.loads(manifest_raw.decode("utf-8"))
                dist_name = _normalized_name(manifest["project"]["name"])
            except (UnicodeDecodeError, KeyError, TypeError, ValueError, tomllib.TOMLDecodeError):
                unknown_dist_members.add(member)
                broken_manifest_members.add(member)
            else:
                if dist_name in members_by_dist:
                    ambiguous_dist_names = True
                else:
                    members_by_dist[dist_name] = member
                try:
                    names, ws_names = _member_dependencies(manifest)
                except (AttributeError, KeyError, TypeError, ValueError):
                    broken_manifest_members.add(member)
                else:
                    member_deps[member] = (frozenset(names), frozenset(ws_names))
            if not has_src and not mapped_any_pkg:
                has_extra_dirs = any(
                    otype == "tree" and cname not in ("tests", "__pycache__") and not cname.startswith(".")
                    for otype, cname, _ in direct_children
                )
                if has_extra_dirs:
                    unmapped_python_members.add(member)
        else:
            unknown_dist_members.add(member)

    for legacy_root in legacy_non_member:
        for otype, cname, _ in children_by_parent.get(legacy_root, []):
            _record_python_child(top_level_map, otype, cname, legacy_root)
        if "/" not in legacy_root and legacy_root.isidentifier():
            top_level_map.setdefault(legacy_root, set()).add(legacy_root)

    # Map repo-root `.py` modules (excluding test/packaging entrypoints) and `scripts/`
    # since `/workspace` is appended to PYTHONPATH.
    excluded_root_dirs = {
        "tests",
        "docs",
        "examples",
        "alembic",
        *workspace_roots,
        *legacy_non_member,
        *(r.split("/", 1)[0] for r in legacy_test_roots if r),
        *(r.split("/", 1)[0] for r in frontend_prefixes if r),
        *(r.split("/", 1)[0] for r in docs_prefixes if r),
    }
    for otype, rel_path in root_entries:
        name = PurePosixPath(rel_path).name
        if name.startswith(".") or name in excluded_root_dirs:
            continue
        if otype == "blob" and name.endswith(".py"):
            stem = name[:-3]
            if stem.isidentifier() and stem not in ("conftest", "setup", "__init__") and stem not in sys.stdlib_module_names:
                top_level_map.setdefault(stem, set()).add(rel_path)
        elif otype == "tree" and name.isidentifier() and name not in sys.stdlib_module_names:
            top_level_map.setdefault(name, set()).add(rel_path)

    # Cached graphs are shared across callers. Freeze the nested mappings too.
    return WorkspaceSourceGraph(
        python_members=tuple(python_members),
        member_src_roots=MappingProxyType(member_src_roots),
        member_non_test_entries=MappingProxyType(member_non_test_entries),
        legacy_non_member_src_roots=legacy_non_member,
        top_level_owners=MappingProxyType({k: frozenset(v) for k, v in top_level_map.items()}),
        members_by_dist=MappingProxyType(members_by_dist),
        member_deps=MappingProxyType(member_deps),
        members_with_manifest=frozenset(members_with_manifest),
        broken_manifest_members=frozenset(broken_manifest_members),
        unknown_dist_members=frozenset(unknown_dist_members),
        ambiguous_dist_names=ambiguous_dist_names,
        unmapped_python_members=frozenset(unmapped_python_members),
        git_ok=True,
        unknown_by_name=MappingProxyType(_unknown_candidates(unknown_dist_members, top_level_map)),
        docs_prefixes=docs_prefixes,
        test_root_tops=frozenset(
            {"tests", *(r.strip("/").split("/", 1)[0] for r in legacy_test_roots if r and r.strip("/"))}
        ),
    )


def _ast_extract_source_imports(
    source_bytes: bytes,
    path: str,
    top_level_owners: Mapping[str, frozenset[str]],
    *,
    test_root_tops: frozenset[str] = frozenset({"tests"}),
) -> tuple[set[str], bool] | None:
    """Parse one candidate `.py` file and confirm imported owners and dynamic imports (None on syntax error)."""
    try:
        tree = ast.parse(source_bytes.decode("utf-8"), filename=path)
    except (UnicodeDecodeError, SyntaxError, ValueError, RecursionError):
        return None

    found_owners: set[str] = set()
    has_dynamic = False

    def _record_dotted(dotted: str) -> None:
        nonlocal has_dynamic
        top = dotted.split(".", 1)[0]
        owners = top_level_owners.get(top)
        if owners:
            found_owners.update(owners)
        elif top in test_root_tops:
            has_dynamic = True

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                _record_dotted(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                _record_dotted(node.module)
        elif isinstance(node, ast.Call):
            func = node.func
            call_name = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else None)
            if call_name in ("__import__", "import_module"):
                parsed = _parse_static_import_call(node)
                if parsed is not None:
                    mod_name, fromlist = parsed
                    _record_dotted(mod_name)
                    for extra_name in fromlist:
                        _record_dotted(f"{mod_name}.{extra_name}")
                else:
                    has_dynamic = True
    return found_owners, has_dynamic


def _scan_dir_imported_owners(
    repo_path: Path,
    commit_sha: str,
    source_dir: str,
    graph: WorkspaceSourceGraph,
    *,
    owner_to_ignore: str,
) -> tuple[frozenset[str], bool] | None:
    """Scan `source_dir` for static/dynamic imports of other owners (with AST verification on grep hits)."""
    return _scan_snapshot_dir(
        repo_path,
        commit_sha,
        source_dir,
        tuple(graph.top_level_owners.items()),
        graph.test_root_tops,
        owner_to_ignore,
    )


@_cache_snapshot(maxsize=512)
def _scan_snapshot_dir(
    repo_path: Path,
    commit_sha: str,
    source_dir: str,
    packages: tuple[tuple[str, frozenset[str]], ...],
    test_root_tops: frozenset[str],
    owner_to_ignore: str,
) -> tuple[frozenset[str], bool] | None:
    top_level_owners = dict(packages)
    candidate_pkgs = sorted(
        {
            pkg
            for pkg, owners in top_level_owners.items()
            if any(o != owner_to_ignore for o in owners)
        }
        | set(test_root_tops)
    )
    patterns: list[str] = []
    for i in range(0, len(candidate_pkgs), _GREP_CHUNK_SIZE):
        chunk = candidate_pkgs[i : i + _GREP_CHUNK_SIZE]
        alt = "|".join(re.escape(p) for p in chunk)
        patterns.append(
            rf"(^|[:;])[[:space:]]*(from[[:space:]]+({alt})([[:space:].]|$)"
            rf"|import[[:space:]]+([^#]*[^A-Za-z0-9_])?({alt})([^A-Za-z0-9_]|$))"
        )
    patterns.append(
        r"([^A-Za-z0-9_]|^)(__import__|import_module)([^A-Za-z0-9_]|$)"
        r"|(^|[:;])[[:space:]]*(from|import)([^A-Za-z0-9_#][^#]*)?\\[[:space:]]*$"
    )

    matched_files: set[str] = set()
    for pat in patterns:
        git_res = _run_git_raw(
            repo_path,
            ["grep", "-l", "-z", "-E", pat, commit_sha, "--", source_dir],
        )
        if git_res is None:
            return None
        rc, stdout = git_res
        if rc == 1:
            continue  # Clean no-match.
        if rc != 0:
            return None
        for entry in stdout.decode("utf-8", errors="surrogateescape").split("\0")[:-1]:
            if ":" in entry:
                rel = entry.split(":", 1)[1]
                if rel.endswith(".py"):
                    matched_files.add(rel)

    if not matched_files:
        return frozenset(), False

    blobs = _batch_read_git_blobs(repo_path, commit_sha, sorted(matched_files))
    found_owners: set[str] = set()
    has_dynamic = False
    for rel in sorted(matched_files):
        raw = blobs.get(rel)
        if raw is None:
            return None
        extracted = _ast_extract_source_imports(
            raw, rel, top_level_owners, test_root_tops=test_root_tops,
        )
        if extracted is None:
            return None
        owners, dyn = extracted
        found_owners.update(o for o in owners if o != owner_to_ignore)
        if dyn:
            has_dynamic = True

    return frozenset(found_owners), has_dynamic


def _owner_for_path(path: str, graph: WorkspaceSourceGraph) -> str | None:
    best: str | None = None
    for candidate in (*graph.python_members, *graph.legacy_non_member_src_roots):
        if path == candidate or path.startswith(candidate + "/"):
            if best is None or len(candidate) > len(best):
                best = candidate
    return best


def _ownership_matched_changed_files(
    changed_files: Sequence[str],
    tests: Sequence[str],
    ownership_map: Mapping[str, Sequence[str]],
) -> set[str]:
    if not ownership_map:
        return set()
    test_set = set(tests)
    matched: set[str] = set()
    for prefix, mapped_tests in ownership_map.items():
        if not test_set.intersection(mapped_tests):
            continue
        for path in changed_files:
            if path.startswith(prefix):
                matched.add(path)
    return matched


def _manifests_healthy(graph: WorkspaceSourceGraph) -> bool:
    if graph.ambiguous_dist_names or graph.broken_manifest_members:
        return False
    for owner in graph.python_members:
        if owner in graph.member_deps:
            _, workspace_names = graph.member_deps[owner]
            if any(
                dep_name not in graph.members_by_dist
                and dep_name not in graph.unknown_by_name
                and not graph.unknown_dist_members
                for dep_name in workspace_names
            ):
                return False
    return True


def _collect_all_python_repo_inputs(
    repo_path: Path,
    commit_sha: str,
    *,
    all_owners: set[str],
    test_roots: Sequence[str],
    python_members: tuple[str, ...],
    frontend_prefixes: tuple[str, ...],
    docs_prefixes: tuple[str, ...],
) -> set[str] | None:
    """Enumerate all importable `.py` files and non-excluded Python roots at `commit_sha`."""
    res = _run_git_raw(repo_path, ["ls-tree", "-r", "--name-only", "-z", commit_sha])
    if res is None or res[0] != 0:
        return None
    excluded_prefixes = (*frontend_prefixes, *docs_prefixes)
    excluded_tops = {p.strip("/").split("/", 1)[0] for p in excluded_prefixes if p and p.strip("/")}
    inputs: set[str] = {
        clean
        for r in (*test_roots, *(f"{m}/tests" for m in python_members))
        if (clean := r.strip("/")) and not _is_frontend_dir(clean, excluded_prefixes)
    }
    covered_prefixes = tuple(f"{p}/" for p in (*all_owners, *inputs) if p)
    for rel in res[1].decode("utf-8", errors="surrogateescape").split("\0")[:-1]:
        if not rel.endswith(".py"):
            continue
        if rel in all_owners or rel in inputs or rel.startswith(covered_prefixes):
            continue
        top = rel.split("/", 1)[0]
        inputs.add(top if "/" in rel and top not in excluded_tops else rel)
    return inputs


def compute_targeted_lane_inputs(
    repo_path: Path | None,
    commit_sha: str,
    *,
    tests: Sequence[str],
    changed_files: Sequence[str],
    test_roots: tuple[str, ...],
    layout_shared_inputs: tuple[str, ...],
    legacy_src_roots: tuple[str, ...],
    frontend_prefixes: tuple[str, ...],
    graph: WorkspaceSourceGraph | None,
    extra: Sequence[str] = (),
    extra_scan_dirs: Sequence[str] = (),
    ownership_map: Mapping[str, Sequence[str]] = (),
    scope_changed_files_to_tests: bool = False,
) -> tuple[str, ...]:
    """Compute sound, workspace-scoped `input_paths` for a targeted Python test lane.

    Returns `()` (disabling `lane_cache`) whenever AST analysis is incomplete, Git fails,
    or a reached workspace member has an unreadable/ambiguous manifest.
    """
    analysis = analyze_test_cache_inputs(
        repo_path,
        commit_sha,
        tests,
        test_roots=test_roots,
        require_complete=True,
        allow_dynamic_fallback=True,
    )
    if analysis is None or repo_path is None:
        return ()

    base_shared = ("tests/conftest.py", "tests/unit/conftest.py", "pyproject.toml", "uv.lock")
    if graph is None or not graph.git_ok:
        return ()

    all_owners = set(graph.python_members) | set(graph.legacy_non_member_src_roots)
    seed_owners: set[str] = set()
    extra_repo_inputs: set[str] = set()
    unresolved_non_stdlib = False
    for mod in analysis.imported_modules:
        top = mod.split(".", 1)[0]
        owners = graph.top_level_owners.get(top)
        if owners:
            for owner in owners:
                if owner in all_owners:
                    seed_owners.add(owner)
                else:
                    extra_repo_inputs.add(owner)
        elif top not in sys.stdlib_module_names:
            unresolved_non_stdlib = True

    ownership_hits = _ownership_matched_changed_files(changed_files, tests, ownership_map)
    closure: set[str] = set()
    dynamic_fallback = analysis.has_dynamic_imports

    if not graph.python_members:
        seed_owners.update(graph.legacy_non_member_src_roots)
    else:
        for path in (*tests, *analysis.test_files):
            owner = _owner_for_path(path, graph)
            if owner is not None:
                seed_owners.add(owner)

        if unresolved_non_stdlib and graph.unmapped_python_members:
            seed_owners.update(graph.unmapped_python_members)

        if not scope_changed_files_to_tests:
            for path in changed_files:
                if _is_frontend_dir(path, frontend_prefixes) and path not in ownership_hits:
                    continue
                owner = _owner_for_path(path, graph)
                if owner is not None:
                    seed_owners.add(owner)
        else:
            for path in ownership_hits:
                owner = _owner_for_path(path, graph)
                if owner is not None:
                    seed_owners.add(owner)
            if not seed_owners:
                # Fallback when tests have no imports or member containment (e.g. stem-mirror stubs).
                for path in changed_files:
                    if _is_frontend_dir(path, frontend_prefixes):
                        continue
                    owner = _owner_for_path(path, graph)
                    if owner is not None:
                        seed_owners.add(owner)

    for scan_dir in extra_scan_dirs:
        clean_dir = scan_dir.strip("/")
        if not clean_dir:
            continue
        scan = _scan_dir_imported_owners(repo_path, commit_sha, clean_dir, graph, owner_to_ignore="")
        if scan is None:
            return ()
        found_owners, has_dyn = scan
        if has_dyn:
            dynamic_fallback = True
        for owner in found_owners:
            if owner in all_owners:
                seed_owners.add(owner)
            else:
                extra_repo_inputs.add(owner)

    pending = list(seed_owners | extra_repo_inputs)
    scanned: set[str] = set()
    while pending:
        item = pending.pop()
        if item in scanned:
            continue
        scanned.add(item)

        if item in graph.python_members:
            closure.add(item)
            if graph.ambiguous_dist_names or item in graph.broken_manifest_members:
                return ()
            if item in graph.member_deps:
                names, workspace_names = graph.member_deps[item]
                for dep_name in names | workspace_names:
                    if dep_name in graph.members_by_dist:
                        pending.append(graph.members_by_dist[dep_name])
                    elif dep_name in graph.unknown_by_name:
                        pending.extend(graph.unknown_by_name[dep_name])
                    elif dep_name in workspace_names:
                        # An explicit workspace source may have an unrelated import name.
                        if not graph.unknown_dist_members:
                            return ()
                        pending.extend(graph.unknown_dist_members)
            scan_dir = graph.member_src_roots.get(item, item)
        elif item in graph.legacy_non_member_src_roots:
            closure.add(item)
            scan_dir = item
        else:
            extra_repo_inputs.add(item)
            scan_dir = item

        scan = _scan_dir_imported_owners(repo_path, commit_sha, scan_dir, graph, owner_to_ignore=item)
        if scan is None:
            return ()
        found_owners, has_dyn = scan
        if has_dyn:
            dynamic_fallback = True
        for other in found_owners:
            if other not in all_owners:
                extra_repo_inputs.add(other)
            if other not in scanned:
                pending.append(other)

    if dynamic_fallback:
        if not _manifests_healthy(graph):
            return ()
        dyn_inputs = _collect_all_python_repo_inputs(
            repo_path,
            commit_sha,
            all_owners=all_owners,
            test_roots=test_roots,
            python_members=graph.python_members,
            frontend_prefixes=frontend_prefixes,
            docs_prefixes=graph.docs_prefixes,
        )
        if dyn_inputs is None:
            return ()
        closure.update(all_owners)
        extra_repo_inputs.update(dyn_inputs)

    if not graph.python_members:
        src_inputs = tuple(dict.fromkeys((*(r.rstrip("/") for r in legacy_src_roots if r), "src")))
        return tuple(
            sorted(
                {
                    *changed_files,
                    *tests,
                    *analysis.test_files,
                    *src_inputs,
                    *base_shared,
                    *extra,
                    *layout_shared_inputs,
                    *extra_repo_inputs,
                }
            )
        )

    result: set[str] = {*tests, *analysis.test_files, *base_shared, *extra, *extra_repo_inputs}
    test_set = set(tests) | set(analysis.test_files)
    test_root_prefixes = tuple(f"{r.strip('/')}/" for r in test_roots if r and r.strip("/"))

    for path in changed_files:
        if path in test_set or path in ownership_hits:
            result.add(path)
            continue
        if _is_frontend_dir(path, frontend_prefixes):
            continue
        owner = _owner_for_path(path, graph)
        if not scope_changed_files_to_tests:
            result.add(path)
        elif owner is not None:
            if owner in closure:
                result.add(path)
        elif not path.startswith(test_root_prefixes):
            result.add(path)

    for owner in closure:
        if owner in graph.member_non_test_entries:
            result.update(graph.member_non_test_entries[owner])
        else:
            result.add(owner)

    return tuple(sorted(result))


def _test_bucket_key(
    path: str,
    members_longest_first: tuple[str, ...],
    legacy_fast_longest_first: tuple[str, ...],
) -> tuple[str, str]:
    for member in members_longest_first:
        if path.startswith(member + "/"):
            return ("member", member)
    for root in legacy_fast_longest_first:
        prefix = root.rstrip("/") + "/"
        if path.startswith(prefix):
            rel = path[len(prefix) :]
            if "/" in rel:
                return ("legacy", f"{root.rstrip('/')}/{rel.split('/', 1)[0]}")
            return ("legacy", root.rstrip("/"))
    return ("other", path.split("/", 1)[0] if "/" in path else "")


def read_git_blob_sizes(
    repo_path: Path | None,
    commit_sha: str,
    paths: Sequence[str],
    *,
    timeout: float = 15.0,
) -> dict[str, int]:
    """Read blob byte sizes for `paths` at `commit_sha` via one `git ls-tree -r -l -z` call."""
    clean_paths = [p.strip("/") for p in dict.fromkeys(paths) if p and p.strip("/")]
    if (
        not clean_paths
        or repo_path is None
        or not repo_path.exists()
        or not commit_sha
        or commit_sha.startswith("-")
    ):
        return {}
    res = _run_git_raw(
        repo_path,
        ["--literal-pathspecs", "ls-tree", "-r", "-l", "-z", commit_sha, "--", *clean_paths],
        timeout=timeout,
    )
    if res is None or res[0] != 0:
        return {}
    sizes: dict[str, int] = {}
    for raw_record in res[1].split(b"\0"):
        if not raw_record:
            continue
        meta, sep, raw_path = raw_record.partition(b"\t")
        if not sep:
            continue
        meta_parts = meta.decode("utf-8", errors="replace").split()
        if len(meta_parts) < 4 or meta_parts[1] != "blob":
            continue
        try:
            size = int(meta_parts[3])
        except ValueError:
            continue
        if size >= 0:
            sizes[raw_path.decode("utf-8", errors="surrogateescape")] = size
    return sizes


def partition_targeted_fast_tests(
    tests: Sequence[str],
    *,
    threshold: int,
    max_shards: int = 3,
    layout_members: tuple[str, ...] = (),
    legacy_fast_roots: tuple[str, ...] = (),
    file_weights: Mapping[str, int] | None = None,
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Deterministically partition heavy targeted `fast` tests into balanced, cache-friendly shards.

    Returns `()` when sharding is disabled (`threshold <= 0`), `max_shards < 2`, or
    `len(tests) < threshold` (so the caller keeps the single `fast` lane unchanged).
    """
    ordered = sorted(dict.fromkeys(tests))
    if threshold <= 0 or max_shards < 2 or len(ordered) < threshold or len(ordered) < 2:
        return ()

    weights = {
        p: max(1, int(file_weights[p])) if file_weights is not None and p in file_weights else 1
        for p in ordered
    }
    members_sorted = tuple(sorted((m.rstrip("/") for m in layout_members if m), key=len, reverse=True))
    legacy_sorted = tuple(sorted((r.rstrip("/") for r in legacy_fast_roots if r), key=len, reverse=True))

    buckets: dict[tuple[str, str], list[str]] = {}
    for path in ordered:
        bkey = _test_bucket_key(path, members_sorted, legacy_sorted)
        buckets.setdefault(bkey, []).append(path)

    # 1. Pure multi-domain fast path when domain buckets are balanced in count & weight.
    bucket_counts = [len(v) for v in buckets.values()]
    bucket_weights = [sum(weights[p] for p in v) for v in buckets.values()]
    max_bucket, min_bucket = max(bucket_counts), min(bucket_counts)
    max_bweight, min_bweight = max(bucket_weights), min(bucket_weights)
    if (
        2 <= len(buckets) <= max_shards
        and all(kind == "member" and key.startswith("domains/") for kind, key in buckets)
        and max_bweight <= 2 * min_bweight
        and (max_bucket <= threshold or (len(buckets) == max_shards and max_bucket <= 2 * min_bucket))
    ):
        return tuple(
            (f"fast-domain-{key.split('/', 1)[1]}", tuple(paths))
            for (_, key), paths in sorted(buckets.items(), key=lambda kv: kv[0][1])
        )

    num_bins = min(len(ordered), max_shards, max(2, (len(ordered) + threshold - 1) // threshold))
    if num_bins < 2:
        return ()

    # 2a. Keep whole-bucket locality if whole-bucket LPT already yields balanced shards.
    if len(buckets) >= num_bins:
        whole_bins: list[list[str]] = [[] for _ in range(num_bins)]
        whole_weights = [0] * num_bins
        for bw, bpaths in sorted(
            ((sum(weights[p] for p in v), v) for v in buckets.values()),
            key=lambda item: (-item[0], -len(item[1]), item[1][0]),
        ):
            idx = min(range(num_bins), key=lambda i: (whole_weights[i], len(whole_bins[i]), i))
            whole_bins[idx].extend(bpaths)
            whole_weights[idx] += bw
        counts = [len(b) for b in whole_bins]
        if min(counts) > 0 and max(whole_weights) * 2 <= min(whole_weights) * 3 and max(counts) * 2 <= min(counts) * 3:
            shards = sorted(tuple(sorted(b)) for b in whole_bins)
            return tuple((f"fast-shard-{i + 1}", s) for i, s in enumerate(shards))

    # 2b. Otherwise, run a single deterministic file-level LPT pass by (-weight, path).
    bins: list[list[str]] = [[] for _ in range(num_bins)]
    bin_weights = [0] * num_bins
    for path in sorted(ordered, key=lambda p: (-weights[p], p)):
        idx = min(range(num_bins), key=lambda i: (bin_weights[i], len(bins[i]), i))
        bins[idx].append(path)
        bin_weights[idx] += weights[path]

    shards = sorted(tuple(sorted(b)) for b in bins if b)
    if len(shards) < 2:
        return ()
    return tuple((f"fast-shard-{i + 1}", s) for i, s in enumerate(shards))


__all__ = [
    "WorkspaceSourceGraph",
    "_is_frontend_dir",
    "_member_dependencies",
    "_normalized_name",
    "compute_targeted_lane_inputs",
    "inspect_workspace_source_graph",
    "partition_targeted_fast_tests",
    "read_git_blob_sizes",
]
