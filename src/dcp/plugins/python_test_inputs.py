"""Mandatory-tier selection merge & AST-based in-repo test cache input discovery.

Cohesive helper module extracted from `dcp.plugins.python_monorepo`:
- Separates mandatory test targets (directly edited tests + explicit `ownership_map` hits)
  from heuristic candidate budgets so mandatory checks are never truncated and satisfy
  monotonicity across combined change sets.
- Resolves in-repo Python test helper modules (relative and absolute imports) and ancestor
  `conftest.py` files directly from a Git tree at `commit_sha` via lightweight AST parsing,
  with cycle/depth guards and graceful degradation on syntax or I/O errors.
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from importlib.util import resolve_name
from pathlib import Path, PurePosixPath

from .python_conftest_scope import ConftestScope, extract_pytest_plugins


@dataclass(frozen=True)
class TieredSelectionResult:
    """Deterministic result of merging mandatory and heuristic targeted test candidates."""

    selected: tuple[str, ...]
    mandatory: tuple[str, ...]
    t0_count: int
    ownership_count: int
    schema_t1_count: int
    direct_count: int
    hop_count: int
    stem_count: int
    heuristic_truncated: int
    direct_truncated: int
    total_candidates: int
    full_recommended: bool
    reasons: tuple[str, ...]


def merge_tiered_targets(
    t0: Sequence[str],
    ownership: Sequence[str],
    schema_t1: Sequence[str],
    direct_same: Sequence[str],
    direct_cross: Sequence[str],
    hop_same: Sequence[str],
    hop_cross: Sequence[str],
    stem_mirrors: Sequence[str],
    cap: int,
    label: str,
    hit_counts: Mapping[str, int] | None = None,
    failure_boost: Collection[str] | None = None,
) -> TieredSelectionResult:
    """Preserve all mandatory targets (`t0` + `ownership`) uncapped; cap heuristic candidates.

    Heuristic candidates (`schema_t1`, direct reverse-importers, 1-hop importers, stem mirrors)
    fill only the remaining budget `max(0, cap - len(mandatory))`. When `len(mandatory) >= cap`,
    all mandatory tests are still preserved 100% and heuristic candidates receive budget 0.
    """
    # Mandatory targets retain path order within each tier regardless of signals.
    t0_u = sorted(set(t0))
    ownership_u = sorted(set(ownership).difference(t0_u))
    mandatory = [*t0_u, *ownership_u]
    ordered = mandatory.copy()
    seen = set(mandatory)
    counts = hit_counts or {}
    boosted = failure_boost or ()

    def _dedupe(items: Sequence[str]) -> list[str]:
        candidates = set(items) - seen
        seen.update(candidates)
        return sorted(candidates, key=lambda p: (-counts.get(p, 0), p not in boosted, p))

    # Heuristic layer: subject to the remaining budget `max(0, cap - len(mandatory))`.
    schema_u = _dedupe(schema_t1)
    direct_u = _dedupe(direct_same) + _dedupe(direct_cross)
    hop_u = _dedupe(hop_same) + _dedupe(hop_cross)
    stem_u = _dedupe(stem_mirrors)

    heuristics = [*schema_u, *direct_u, *hop_u, *stem_u]
    budget = max(0, int(cap) - len(mandatory))
    total_candidates = len(mandatory) + len(heuristics)

    reasons: list[str] = []
    full_recommended = False
    heuristic_truncated = 0
    direct_truncated = 0

    if total_candidates > 0:
        t1_total = len(ownership_u) + len(schema_u)
        reasons.append(
            f"targeted_{label}_tiers:"
            f"mandatory={len(mandatory)},"
            f"t0={len(t0_u)},"
            f"ownership={len(ownership_u)},"
            f"t1={t1_total},"
            f"direct={len(direct_u)},"
            f"hop={len(hop_u)},"
            f"stem={len(stem_u)}"
        )

    if len(heuristics) > budget:
        selected_heuristics = heuristics[:budget]
        ordered.extend(selected_heuristics)
        heuristic_truncated = len(heuristics) - len(selected_heuristics)
        full_recommended = True
        reasons.append(f"targeted_{label}_capped:{len(ordered)}/{total_candidates}")
        reasons.append(f"targeted_{label}_heuristic_truncated:{heuristic_truncated}")
        high_priority_heuristics = len(schema_u) + len(direct_u)
        if high_priority_heuristics > budget:
            direct_truncated = high_priority_heuristics - budget
            reasons.append(f"targeted_{label}_direct_truncated:{direct_truncated}")
    else:
        ordered.extend(heuristics)

    return TieredSelectionResult(
        selected=tuple(ordered),
        mandatory=tuple(mandatory),
        t0_count=len(t0_u),
        ownership_count=len(ownership_u),
        schema_t1_count=len(schema_u),
        direct_count=len(direct_u),
        hop_count=len(hop_u),
        stem_count=len(stem_u),
        heuristic_truncated=heuristic_truncated,
        direct_truncated=direct_truncated,
        total_candidates=total_candidates,
        full_recommended=full_recommended,
        reasons=tuple(reasons),
    )


def _ancestor_inputs(paths: Sequence[str]) -> tuple[str, ...]:
    """Pytest loads ancestor fixtures and Python imports each package initializer."""
    return tuple(dict.fromkeys(
        (parent / name).as_posix()
        for path in paths
        for parent in PurePosixPath(path).parents
        for name in ("conftest.py", "__init__.py")
    ))


def _is_git_oid(value: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", value or ""))


@dataclass(frozen=True)
class _GitSnapshot:
    """Read at the original commit on a miss, compare only the requested subtrees."""

    commit_sha: str = field(compare=False)
    roots: tuple[tuple[str, str], ...] = ()


@lru_cache(maxsize=2048)
def _read_git_oids(repo: Path, commit: str, paths: tuple[str, ...]) -> _GitSnapshot:
    # Let failures escape the LRU. Missing optional fixtures in a successful
    # batch are represented explicitly so their creation changes the key.
    git = ["git", "-C", str(repo)]
    if len(paths) == 1:
        raw = subprocess.check_output(
            [*git, "rev-parse", "--verify", "--end-of-options", f"{commit}:{paths[0]}"],
            stderr=subprocess.DEVNULL, timeout=15,
        )
        entries = {paths[0]: raw.decode("ascii").strip()}
    else:
        raw = subprocess.check_output(
            [*git, "--literal-pathspecs", "ls-tree", "-z", commit, "--", *paths],
            stderr=subprocess.DEVNULL, timeout=15,
        )
        entries = {}
        for record in raw.split(b"\0"):
            if record:
                meta, path = record.split(b"\t", 1)
                _, _, oid = meta.split()
                entries[path.decode("utf-8", "surrogateescape")] = oid.decode("ascii")
    if not all(_is_git_oid(oid) for oid in entries.values()) or not entries.keys() <= set(paths):
        raise ValueError("invalid Git tree listing")
    return _GitSnapshot(commit, tuple((p, entries.get(p, "")) for p in paths))


def _resolve_git_oids(repo_path: Path, commit_sha: str, rel_paths: Sequence[str]) -> _GitSnapshot:
    """Resolve literal, non-overlapping roots, bypassing caches for refs or failed reads."""
    if rel_paths and _is_git_oid(commit_sha):
        try:
            return _read_git_oids(repo_path.resolve(), commit_sha, tuple(rel_paths))
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    return _GitSnapshot(commit_sha)


@lru_cache(maxsize=128)
def _list_snapshot_py_files(repo: Path, snapshot: _GitSnapshot) -> frozenset[str]:
    specs = tuple(path for path, _ in snapshot.roots)
    return _read_py_files(repo, snapshot.commit_sha, specs, timeout=15.0)


def _read_py_files(repo: Path, commit: str, specs: tuple[str, ...], timeout: float) -> frozenset[str]:
    raw = subprocess.check_output(
        ["git", "-C", str(repo), "--literal-pathspecs", "ls-tree", "-r", "--name-only", "-z", commit, "--", *specs],
        stderr=subprocess.DEVNULL, timeout=timeout,
    )
    paths = raw.decode("utf-8", errors="surrogateescape").split("\0")
    return frozenset(p for p in paths if p.endswith(".py"))


def _list_repo_py_files(
    repo_path: Path,
    commit_sha: str,
    search_specs: Sequence[str],
    *,
    timeout: float = 15.0,
) -> frozenset[str]:
    """List Python files once per distinct set of test trees and ancestor fixtures."""
    paths = {s.strip("/") for s in search_specs if s and s.strip("/")}
    specs = tuple(sorted(p for p in paths if not any(a.as_posix() in paths for a in PurePosixPath(p).parents)))
    if not specs:
        return frozenset()
    try:
        if timeout == 15.0:
            snapshot = _resolve_git_oids(repo_path, commit_sha, specs)
            if snapshot.roots:
                return _list_snapshot_py_files(repo_path.resolve(), snapshot)
        return _read_py_files(repo_path, commit_sha, specs, timeout)
    except (OSError, subprocess.SubprocessError):
        return frozenset()


def _batch_read_git_blobs(
    repo_path: Path,
    commit_sha: str,
    paths: Sequence[str],
    *,
    timeout: float = 15.0,
) -> dict[str, bytes]:
    """Read multiple blobs at `commit_sha` via one `git cat-file --batch` invocation."""
    valid_paths = [p for p in dict.fromkeys(paths) if p and "\n" not in p and "\r" not in p and "\0" not in p]
    if not valid_paths:
        return {}
    stdin_payload = "".join(f"{commit_sha}:{p}\n" for p in valid_paths).encode("utf-8")
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), "cat-file", "--batch"],
            input=stdin_payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if proc.returncode != 0:
        return {}

    buf = proc.stdout
    pos = 0
    total = len(buf)
    result: dict[str, bytes] = {}
    for rel_path in valid_paths:
        nl = buf.find(b"\n", pos)
        if nl < 0:
            break
        header = buf[pos:nl].decode("utf-8", errors="replace")
        pos = nl + 1
        parts = header.rsplit(" ", 2)
        if len(parts) != 3 or parts[1] not in ("blob", "tree", "commit", "tag"):
            # Missing or ambiguous entry (e.g. `<query> missing`) has no body.
            continue
        try:
            size = int(parts[2])
        except ValueError:
            break
        end = pos + size
        if end > total:
            break
        if parts[1] == "blob":
            result[rel_path] = buf[pos:end]
        pos = end + 1  # skip trailing newline after object payload
    return result


def _match_module_under_base(
    base_dir: PurePosixPath,
    module_parts: Sequence[str],
    known_py_files: frozenset[str],
) -> list[str]:
    """Resolve `module_parts` relative to `base_dir` into existing `.py` files (including package `__init__.py`)."""
    if not module_parts:
        return []
    hits: list[str] = []
    cur = base_dir
    for idx, part in enumerate(module_parts):
        if not part or part in (".", ".."):
            return hits
        cur = PurePosixPath(part) if str(cur) in ("", ".") else cur / part
        is_last = idx == len(module_parts) - 1
        if is_last:
            py_cand = f"{cur.as_posix()}.py"
            init_cand = f"{cur.as_posix()}/__init__.py"
            if py_cand in known_py_files:
                hits.append(py_cand)
            if init_cand in known_py_files:
                hits.append(init_cand)
        else:
            init_cand = f"{cur.as_posix()}/__init__.py"
            if init_cand in known_py_files:
                hits.append(init_cand)
    return hits


def _candidate_absolute_bases(current_path: str, test_roots: tuple[str, ...]) -> list[PurePosixPath]:
    """Return candidate import base directories for a test/helper file (current dir + containing test roots)."""
    bases: list[PurePosixPath] = []
    seen: set[str] = set()

    def _add(p: PurePosixPath) -> None:
        key = "" if str(p) in ("", ".") else p.as_posix()
        if key not in seen:
            seen.add(key)
            bases.append(PurePosixPath(key) if key else PurePosixPath("."))

    cur_dir = PurePosixPath(current_path).parent
    _add(cur_dir)
    for root in test_roots:
        clean = root.strip("/")
        if clean and (current_path == clean or current_path.startswith(clean + "/")):
            _add(PurePosixPath(clean))
    return bases


# Keep the from-list paired with its base. An imported attribute can also
# denote a submodule, whereas a plain import must resolve the entire name.
_ModuleImport = tuple[str, tuple[str, ...]]


@dataclass(frozen=True)
class TestCacheInputsAnalysis:
    """Test dependencies and any paths requiring a wider scan beyond the AST traversal."""

    test_files: tuple[str, ...]
    imported_modules: frozenset[str]
    has_dynamic_imports: bool = False
    import_requests: frozenset[_ModuleImport] = frozenset()
    truncated_dirs: tuple[str, ...] = ()


def _is_valid_dotted_name(name: str) -> bool:
    return all(part.isidentifier() for part in name.split("."))


def _bind_call_args(node: ast.Call, params: tuple[str, ...]) -> dict[str, ast.AST] | None:
    if (
        len(node.args) > len(params)
        or any(isinstance(a, ast.Starred) for a in node.args)
        or any(kw.arg is None for kw in node.keywords)
    ):
        return None
    bound = {params[i]: arg for i, arg in enumerate(node.args)}
    for kw in node.keywords:
        if kw.arg not in params or kw.arg in bound:
            return None
        bound[kw.arg] = kw.value
    return bound


def _parse_static_import_call(node: ast.Call) -> tuple[str, tuple[str, ...]] | None:
    """Return `(dotted_module, fromlist)` for static literal `__import__`/`import_module`, else `None`."""
    func = node.func
    call_name = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else None)
    if call_name == "import_module":
        bound = _bind_call_args(node, ("name", "package"))
        if bound is None:
            return None
        name_expr = bound.get("name")
        if not (isinstance(name_expr, ast.Constant) and isinstance(name_expr.value, str) and name_expr.value):
            return None
        mod_name = name_expr.value
        if mod_name.startswith("."):
            pkg_expr = bound.get("package")
            if not (isinstance(pkg_expr, ast.Constant) and isinstance(pkg_expr.value, str) and pkg_expr.value):
                return None
            try:
                mod_name = resolve_name(mod_name, pkg_expr.value)
            except (ImportError, ValueError):
                return None
        return (mod_name, ()) if _is_valid_dotted_name(mod_name) else None

    if call_name == "__import__":
        bound = _bind_call_args(node, ("name", "globals", "locals", "fromlist", "level"))
        if bound is None:
            return None
        if "level" in bound:
            lvl = bound["level"]
            if not (
                isinstance(lvl, ast.Constant)
                and isinstance(lvl.value, int)
                and not isinstance(lvl.value, bool)
                and lvl.value == 0
            ):
                return None
        name_expr = bound.get("name")
        if not (isinstance(name_expr, ast.Constant) and isinstance(name_expr.value, str)):
            return None
        mod_name = name_expr.value
        if not _is_valid_dotted_name(mod_name):
            return None
        fl_expr = bound.get("fromlist")
        if fl_expr is None or (isinstance(fl_expr, ast.Constant) and fl_expr.value is None):
            return mod_name, ()
        if isinstance(fl_expr, (ast.List, ast.Tuple, ast.Set)) and all(
            isinstance(e, ast.Constant) and isinstance(e.value, str) for e in fl_expr.elts
        ):
            fl_vals = tuple(e.value for e in fl_expr.elts)
            if all(_is_valid_dotted_name(v) for v in fl_vals):
                return mod_name, fl_vals
        return None
    return None


def _resolve_imports_from_ast(
    current_path: str,
    tree: ast.AST,
    known_py_files: frozenset[str],
    test_roots: tuple[str, ...],
    *,
    require_complete: bool = False,
    allow_dynamic_fallback: bool = False,
) -> tuple[list[str], set[_ModuleImport], bool] | None:
    """Extract in-repo test `.py` modules, absolute module imports, and dynamic-import flag from `tree`."""
    current_dir = PurePosixPath(current_path).parent
    current_parts = () if str(current_dir) in ("", ".") else current_dir.parts
    local_bases = _candidate_absolute_bases(current_path, test_roots)
    repo_root = PurePosixPath(".")
    stdlib = sys.stdlib_module_names

    resolved: list[str] = []
    seen: set[str] = set()
    import_requests: set[_ModuleImport] = set()
    has_dynamic = False

    def _record(paths: Sequence[str]) -> None:
        for p in paths:
            if p not in seen:
                seen.add(p)
                resolved.append(p)

    def _resolve_absolute(dotted: str, extra_names: Sequence[str] = ()) -> bool:
        parts = tuple(p for p in dotted.split(".") if p)
        if not parts:
            return False
        extra_tuples = [
            (*parts, *ep)
            for name in extra_names
            if name and name != "*" and (ep := tuple(p for p in name.split(".") if p))
        ]
        import_requests.add((".".join(parts), tuple(extra_names)))
        bases = (repo_root,) if parts[0] in stdlib else (repo_root, *local_bases)
        for base in bases:
            _record(_match_module_under_base(base, parts, known_py_files))
        if parts[0] in stdlib:
            for full_parts in extra_tuples:
                _record(_match_module_under_base(repo_root, full_parts, known_py_files))
            return True
        all_matched = True
        for target_parts in (extra_tuples or [parts]):
            matched_exact = False
            for base in bases:
                _record(_match_module_under_base(base, target_parts, known_py_files))
                rel = PurePosixPath(*target_parts) if str(base) in ("", ".") else base.joinpath(*target_parts)
                prefix = rel.as_posix()
                if f"{prefix}.py" in known_py_files or f"{prefix}/__init__.py" in known_py_files:
                    matched_exact = True
            if not matched_exact:
                all_matched = False
        return all_matched

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            call_name = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else None)
            if call_name in ("__import__", "import_module"):
                parsed_call = _parse_static_import_call(node)
                if parsed_call is None:
                    has_dynamic = True
                    if require_complete and not allow_dynamic_fallback:
                        return None
                else:
                    matched_known = _resolve_absolute(*parsed_call)
                    if require_complete and not allow_dynamic_fallback and not matched_known:
                        return None
            elif call_name == "importorskip":
                arg_expr: ast.AST | None = node.args[0] if node.args else None
                if arg_expr is None:
                    for kw in node.keywords:
                        if kw.arg == "modname":
                            arg_expr = kw.value
                            break
                if isinstance(arg_expr, ast.Constant) and isinstance(arg_expr.value, str) and _is_valid_dotted_name(arg_expr.value):
                    _resolve_absolute(arg_expr.value)
                else:
                    has_dynamic = True
                    if require_complete and not allow_dynamic_fallback:
                        return None
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            plugins = extract_pytest_plugins(node)
            if plugins is None:
                has_dynamic = True
                if require_complete and not allow_dynamic_fallback:
                    return None
            else:
                for plugin in plugins:
                    _resolve_absolute(plugin)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                _resolve_absolute(alias.name)
        elif isinstance(node, ast.ImportFrom):
            alias_names = [a.name for a in node.names]
            if node.level > 0:
                up = node.level - 1
                if up >= len(current_parts):
                    if require_complete:
                        return None
                    continue
                base_dir = PurePosixPath(*current_parts[: len(current_parts) - up])
                init = (base_dir / "__init__.py").as_posix()
                if init in known_py_files:
                    _record((init,))  # Includes named re-exports in "from . import VALUE".
                mod_parts = tuple(node.module.split(".")) if node.module else ()
                if mod_parts:
                    hits = _match_module_under_base(base_dir, mod_parts, known_py_files)
                    module = base_dir.joinpath(*mod_parts)
                    if require_complete and not {f"{module}.py", f"{module}/__init__.py"}.intersection(hits):
                        return None
                    _record(hits)
                for name in alias_names:
                    hits = [] if name == "*" else _match_module_under_base(base_dir, (*mod_parts, name), known_py_files)
                    if require_complete and not mod_parts and not hits and init not in known_py_files:
                        return None
                    _record(hits)
            elif node.module:
                _resolve_absolute(node.module, alias_names)

    return resolved, import_requests, has_dynamic


def analyze_test_cache_inputs(
    repo_path: Path | None,
    commit_sha: str,
    selected_tests: Sequence[str],
    *,
    test_roots: Sequence[str] = (),
    max_depth: int = 12,
    max_files: int = 1024,
    require_complete: bool = False,
    allow_dynamic_fallback: bool = False,
) -> TestCacheInputsAnalysis | None:
    """Collect in-repo test helper modules, ancestor fixtures/initializers, and static imports.

    Reads files directly from `repo_path` at `commit_sha` (works with bare repos), performs
    bounded BFS AST import resolution with cycle protection, and degrades safely on syntax
    errors or Git failures. Complete analysis rejects unreadable or invalid files. When
    `allow_dynamic_fallback=True`, callers can widen inputs for dynamic imports/plugins
    and scan `truncated_dirs` for dependencies beyond the traversal bounds.
    """
    if (
        not selected_tests
        or repo_path is None
        or not repo_path.exists()
        or not commit_sha
        or commit_sha.startswith("-")
    ):
        return None if require_complete else TestCacheInputsAnalysis((), frozenset())

    norm_selected = tuple(dict.fromkeys(p.strip("/") for p in selected_tests if p and p.strip("/")))
    if not norm_selected:
        return None if require_complete else TestCacheInputsAnalysis((), frozenset())

    root_candidates: list[str] = [r.strip("/") for r in (*test_roots, "tests") if r and r.strip("/")]
    for test_path in norm_selected:
        if not any(test_path == r or test_path.startswith(r + "/") for r in root_candidates):
            top = test_path.split("/", 1)[0]
            if top and top != test_path:
                root_candidates.append(top)
    eff_test_roots = tuple(dict.fromkeys(root_candidates))

    ancestor_inputs = _ancestor_inputs(norm_selected)
    known_py_files = _list_repo_py_files(
        repo_path,
        commit_sha,
        (*eff_test_roots, *norm_selected, *ancestor_inputs),
    )
    if not known_py_files:
        return None if require_complete else TestCacheInputsAnalysis((), frozenset())

    if require_complete and not known_py_files.issuperset(norm_selected):
        return None
    existing = [p for p in ancestor_inputs if p in known_py_files]
    conftests = {p for p in existing if PurePosixPath(p).name == "conftest.py"} - set(norm_selected)
    scope = ConftestScope()
    discovered: set[str] = set(existing)
    import_requests: set[_ModuleImport] = set()
    has_dynamic_imports = False

    frontier: list[str] = [p for p in (*norm_selected, *existing) if p in known_py_files]
    visited: set[str] = set()

    def resolve(path: str, tree: ast.Module) -> bool:
        nonlocal has_dynamic_imports
        parsed = _resolve_imports_from_ast(
            path,
            tree,
            known_py_files,
            eff_test_roots,
            require_complete=require_complete,
            allow_dynamic_fallback=allow_dynamic_fallback,
        )
        if parsed is None:
            return False
        deps, mods, file_has_dynamic = parsed
        has_dynamic_imports |= file_has_dynamic
        import_requests.update(mods)
        for dep in deps:
            discovered.add(dep)
            if dep not in visited:
                frontier.append(dep)
        return True

    for _depth in range(max(0, max_depth) + 1):
        batch = [p for p in dict.fromkeys(frontier) if p not in visited]
        if not batch or len(visited) >= max_files:
            break
        remaining = max_files - len(visited)
        if len(batch) > remaining:
            batch = batch[:remaining]
        visited.update(batch)

        blobs = _batch_read_git_blobs(repo_path, commit_sha, batch)
        frontier = []
        for path in batch:
            raw = blobs.get(path)
            if raw is None:
                if require_complete:
                    return None
                continue
            try:
                source = raw.decode("utf-8")
                tree = ast.parse(source, filename=path)
            except (UnicodeDecodeError, SyntaxError, ValueError, RecursionError):
                if require_complete:
                    return None
                continue
            if path in conftests:
                scope.add(path, tree)
            else:
                if conftests:
                    scope.observe(tree)
                if not resolve(path, tree):
                    return None
        for path, tree in scope.take_active():
            if not resolve(path, tree):
                return None

    truncated_dirs: tuple[str, ...] = ()
    if require_complete:
        if not {*norm_selected, *discovered} <= visited:
            if not allow_dynamic_fallback:
                return None
            # Unvisited helpers can request any fixture, including one outside
            # the truncated subtree. Include its imports before computing bounds.
            for path, tree in scope.take_active(full=True):
                if not resolve(path, tree):
                    return None
            unvisited = {*norm_selected, *discovered} - visited
            truncated_dirs = tuple(sorted({p.rpartition("/")[0] or p for p in unvisited}))
        # Absent initializers and conftest.py files also define package/fixture
        # boundaries; include them so creating one invalidates older cache keys.
        discovered.update(ancestor_inputs)
    return TestCacheInputsAnalysis(
        test_files=tuple(sorted(discovered)),
        imported_modules=frozenset(
            dotted for base, names in import_requests
            for dotted in (base, *(f"{base}.{name}" for name in names if name and name != "*"))
        ),
        import_requests=frozenset(import_requests),
        has_dynamic_imports=has_dynamic_imports,
        truncated_dirs=truncated_dirs,
    )


def collect_test_cache_inputs(
    repo_path: Path | None,
    commit_sha: str,
    selected_tests: Sequence[str],
    *,
    test_roots: Sequence[str] = (),
    max_depth: int = 12,
    max_files: int = 1024,
    require_complete: bool = False,
) -> tuple[str, ...] | None:
    """Collect in-repo test helper modules imported by `selected_tests` and ancestor fixtures and initializers."""
    analysis = analyze_test_cache_inputs(
        repo_path,
        commit_sha,
        selected_tests,
        test_roots=test_roots,
        max_depth=max_depth,
        max_files=max_files,
        require_complete=require_complete,
    )
    return None if analysis is None else analysis.test_files


__all__ = [
    "TestCacheInputsAnalysis",
    "TieredSelectionResult",
    "analyze_test_cache_inputs",
    "collect_test_cache_inputs",
    "merge_tiered_targets",
]
