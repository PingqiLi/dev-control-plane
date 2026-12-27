"""Fail-closed PG integration splitting and incremental lint lane helpers for `python_monorepo`."""

from __future__ import annotations

import ast
import io
import re
import subprocess
import sys
import tokenize
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from ..core.contracts import CheckCommand
from .python_test_inputs import (
    _batch_read_git_blobs,
    _candidate_absolute_bases,
    _list_repo_py_files,
)

DEFAULT_PG_INTEGRATION_MARKERS: tuple[str, ...] = (
    "psycopg",
    "asyncpg",
    "pg8000",
    "postgresql",
    "postgres",
    "DATABASE_URL",
    "DCP_TEST_PG_URL",
    "pg_url",
    "pg_dsn",
    "pg_engine",
    "pg_session",
    "pg_pool",
    "pg_conn",
    "pg_db",
    "alembic",
    "initdb",
    "pg_ctl",
    "pg_isready",
    "pg_dump",
    "psql",
    "pytest.mark.postgres",
    "pytest.mark.pg",
)

_LINT_CONFIG_CANDIDATES: tuple[str, ...] = ("ruff.toml", ".ruff.toml")
_PYTEST_HOOK_NAMES: frozenset[str] = frozenset(
    {
        "pytest_configure",
        "pytest_sessionfinish",
        "pytest_collection_modifyitems",
        "pytest_unconfigure",
        "pytest_addoption",
        "pytest_sessionstart",
        "pytest_runtest_setup",
        "pytest_runtest_call",
        "pytest_runtest_protocol",
    }
)
_PURE_HELPER_CALL_NAMES: frozenset[str] = frozenset(
    {"Path", "PurePosixPath", "PurePath", "frozenset", "set", "tuple", "list", "dict", "str", "int", "bool"}
)
_PURE_HELPER_METHODS: frozenset[str] = frozenset(
    {"compile", "sub", "get", "getenv", "resolve", "strip", "lstrip", "rstrip", "lower", "upper", "join"}
)
_ENV_READ_PG_URL_RE = re.compile(
    r"\b(?:os\s*\.\s*)?(?:environ(?:\s*\.\s*get)?|getenv)\s*[\[(]\s*['\"]postgres_url['\"]",
    re.IGNORECASE,
)
_POSTGRES_URL_KEY_RE = re.compile(r"\bpostgres_url\b", re.IGNORECASE)
_PG_TEST_FILENAME_RE = re.compile(r"_(?:pg\d*|postgres\d*)\.py\Z", re.IGNORECASE)


def _byte_to_char_col(lines: list[str], lineno: int, byte_col: int) -> int:
    if lineno < 1 or lineno > len(lines):
        return byte_col
    return len(lines[lineno - 1].encode("utf-8")[:byte_col].decode("utf-8", errors="ignore"))


def _collect_docstring_spans(
    source: str,
    tree: ast.AST,
) -> list[tuple[tuple[int, int], tuple[int, int]]]:
    """Return char-offset `((start_line, start_col), (end_line, end_col))` spans for AST docstrings."""
    lines = source.splitlines(keepends=True)
    spans: list[tuple[tuple[int, int], tuple[int, int]]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                const = node.body[0].value
                if const.end_lineno is not None and const.end_col_offset is not None:
                    start = (const.lineno, _byte_to_char_col(lines, const.lineno, const.col_offset))
                    end = (const.end_lineno, _byte_to_char_col(lines, const.end_lineno, const.end_col_offset))
                    spans.append((start, end))
    return spans


def _extract_code_tokens(
    source: str,
    tree: ast.AST,
) -> list[tuple[int, str]] | None:
    """Tokenize `source` stripping `#` comments and AST docstrings while keeping runtime strings."""
    doc_spans = _collect_docstring_spans(source, tree)
    tokens: list[tuple[int, str]] = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type in (
                tokenize.COMMENT,
                tokenize.NL,
                tokenize.NEWLINE,
                tokenize.INDENT,
                tokenize.DEDENT,
                tokenize.ENCODING,
                tokenize.ENDMARKER,
            ):
                continue
            if tok.type == tokenize.STRING and any(
                start <= tok.start and tok.end <= end for start, end in doc_spans
            ):
                continue
            tokens.append((tok.start[0], tok.string))
    except (tokenize.TokenError, IndentationError, ValueError):
        return None
    return tokens


def _tokens_text(
    tokens: Sequence[tuple[int, str]],
    *,
    start_line: int | None = None,
    end_line: int | None = None,
) -> str:
    if start_line is None and end_line is None:
        return " ".join(text for _, text in tokens)
    lo = 1 if start_line is None else start_line
    hi = end_line
    return " ".join(text for line, text in tokens if line >= lo and (hi is None or line <= hi))


def _code_has_marker(code_text: str, lowered_markers: tuple[str, ...]) -> bool:
    """Check whether executable code text hits any PG marker (ignoring non-env `postgres_url` keys)."""
    effective = code_text
    if not _ENV_READ_PG_URL_RE.search(effective):
        effective = _POSTGRES_URL_KEY_RE.sub("", effective)
    folded = effective.casefold()
    return any(marker in folded for marker in lowered_markers)


def _text_has_marker(text: str, lowered_markers: tuple[str, ...]) -> bool:
    folded = text.casefold()
    return any(marker in folded for marker in lowered_markers)


def _is_pytest_fixture_decorator(dec: ast.AST) -> tuple[bool, bool, str | None]:
    """Return `(is_fixture, autouse, explicit_name)` for a decorator AST node."""
    target = dec.func if isinstance(dec, ast.Call) else dec
    is_fix = (
        (isinstance(target, ast.Name) and target.id == "fixture")
        or (isinstance(target, ast.Attribute) and target.attr == "fixture")
    )
    if not is_fix:
        return False, False, None
    autouse = False
    explicit_name: str | None = None
    if isinstance(dec, ast.Call):
        for kw in dec.keywords:
            if kw.arg == "autouse":
                if isinstance(kw.value, ast.Constant) and kw.value.value is False:
                    autouse = False
                else:
                    # Non-False or dynamic autouse -> treat conservatively as True.
                    autouse = True
            elif kw.arg == "name" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                explicit_name = kw.value.value
    return True, autouse, explicit_name


def _func_param_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    args = node.args
    names = {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
    names.discard("self")
    names.discard("cls")
    return names


def _referenced_names(node: ast.AST) -> set[str]:
    return {sub.id for sub in ast.walk(node) if isinstance(sub, ast.Name)}


def _extract_usefixtures_and_dynamic(tree: ast.AST) -> tuple[set[str], bool]:
    """Extract fixture names referenced via `usefixtures` or `getfixturevalue`, plus dynamic flag."""
    refs: set[str] = set()
    dynamic = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_usefixtures = (
            (isinstance(func, ast.Attribute) and func.attr == "usefixtures")
            or (isinstance(func, ast.Name) and func.id == "usefixtures")
        )
        if is_usefixtures:
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    refs.add(arg.value)
                else:
                    dynamic = True
            continue
        is_getfix = (
            (isinstance(func, ast.Attribute) and func.attr == "getfixturevalue")
            or (isinstance(func, ast.Name) and func.id == "getfixturevalue")
        )
        if is_getfix:
            if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                refs.add(node.args[0].value)
            else:
                dynamic = True
    return refs, dynamic


def _is_pure_constant_expr(node: ast.AST | None) -> bool:
    """Return True if `node` is a side-effect-free constant/path/regex/env-lookup expression."""
    if node is None or isinstance(node, (ast.Constant, ast.Name)):
        return True
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(_is_pure_constant_expr(elt) for elt in node.elts)
    if isinstance(node, ast.Dict):
        return all(_is_pure_constant_expr(k) and _is_pure_constant_expr(v) for k, v in zip(node.keys, node.values))
    if isinstance(node, ast.UnaryOp):
        return _is_pure_constant_expr(node.operand)
    if isinstance(node, ast.BinOp):
        return _is_pure_constant_expr(node.left) and _is_pure_constant_expr(node.right)
    if isinstance(node, ast.JoinedStr):
        return all(_is_pure_constant_expr(v) for v in node.values)
    if isinstance(node, ast.FormattedValue):
        return _is_pure_constant_expr(node.value)
    if isinstance(node, ast.Attribute):
        return _is_pure_constant_expr(node.value)
    if isinstance(node, ast.Subscript):
        return _is_pure_constant_expr(node.value) and _is_pure_constant_expr(node.slice)
    if isinstance(node, ast.IfExp):
        return (
            _is_pure_constant_expr(node.test)
            and _is_pure_constant_expr(node.body)
            and _is_pure_constant_expr(node.orelse)
        )
    if isinstance(node, ast.Call):
        func = node.func
        allowed = (
            (isinstance(func, ast.Name) and func.id in _PURE_HELPER_CALL_NAMES)
            or (
                isinstance(func, ast.Attribute)
                and func.attr in _PURE_HELPER_METHODS
                and _is_pure_constant_expr(func.value)
            )
        )
        return allowed and all(_is_pure_constant_expr(a) for a in node.args) and all(
            _is_pure_constant_expr(kw.value) for kw in node.keywords
        )
    return False


def _expr_is_env_or_config_lookup(node: ast.AST | None, pg_url_helpers: set[str]) -> bool:
    """Return True if `node` reads an env var, pytest config option, or PG URL helper."""
    if node is None:
        return False
    for sub in ast.walk(node):
        if isinstance(sub, ast.Attribute) and sub.attr in ("environ", "getenv", "getoption", "workerinput"):
            return True
        if isinstance(sub, ast.Name) and (sub.id == "getenv" or sub.id in pg_url_helpers):
            return True
        if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == "getattr":
            if len(sub.args) >= 2 and isinstance(sub.args[1], ast.Constant) and isinstance(sub.args[1].value, str):
                if sub.args[1].value in ("workerinput", "option"):
                    return True
    return False


def _if_body_early_returns(stmts: Sequence[ast.stmt]) -> bool:
    return bool(stmts) and any(isinstance(s, ast.Return) for s in stmts)


def _hook_has_env_or_config_guard(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    tokens: Sequence[tuple[int, str]],
    lowered_markers: tuple[str, ...],
    pg_symbols: set[str],
) -> bool:
    """Return True if a pytest hook gates its PG logic behind an env/config early return or `if`."""
    pg_url_helpers = {name for name in pg_symbols if "url" in name.casefold() or "pg" in name.casefold()}
    guarded_vars: set[str] = set()

    def _stmt_hits_pg(stmt: ast.stmt) -> bool:
        txt = _tokens_text(tokens, start_line=stmt.lineno, end_line=stmt.end_lineno)
        return _code_has_marker(txt, lowered_markers) or bool(_referenced_names(stmt) & pg_symbols)

    def _cond_is_guarded(test: ast.AST) -> bool:
        return _expr_is_env_or_config_lookup(test, pg_url_helpers) or bool(_referenced_names(test) & guarded_vars)

    body = list(fn.body)
    # Skip leading docstring expression if present.
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]

    saw_unprotected_pg = False
    for stmt in body:
        if isinstance(stmt, ast.Assign) and _expr_is_env_or_config_lookup(stmt.value, pg_url_helpers):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name):
                    guarded_vars.add(tgt.id)
            continue
        if isinstance(stmt, ast.AnnAssign) and _expr_is_env_or_config_lookup(stmt.value, pg_url_helpers):
            if isinstance(stmt.target, ast.Name):
                guarded_vars.add(stmt.target.id)
            continue
        if isinstance(stmt, ast.If) and _cond_is_guarded(stmt.test):
            if _if_body_early_returns(stmt.body) and not saw_unprotected_pg:
                return True
            if _if_body_early_returns(stmt.orelse) and not saw_unprotected_pg:
                return True
            # Wrapping guard: PG logic is inside the guarded branch; continue checking remaining stmts.
            if not any(_stmt_hits_pg(s) for s in stmt.orelse):
                continue
        if _stmt_hits_pg(stmt):
            saw_unprotected_pg = True
    return not saw_unprotected_pg


def _class_has_executable_pg_side_effect(
    cls_node: ast.ClassDef,
    tokens: Sequence[tuple[int, str]],
    lowered_markers: tuple[str, ...],
    pg_symbols: set[str],
) -> bool:
    for item in cls_node.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Pass, ast.AnnAssign)):
            continue
        if isinstance(item, ast.Expr) and isinstance(item.value, ast.Constant) and isinstance(item.value.value, str):
            continue
        if isinstance(item, ast.Assign) and _is_pure_constant_expr(item.value):
            continue
        txt = _tokens_text(tokens, start_line=item.lineno, end_line=item.end_lineno)
        if _code_has_marker(txt, lowered_markers) or bool(_referenced_names(item) & pg_symbols):
            return True
    return False


def _assign_target_names(stmt: ast.Assign | ast.AnnAssign) -> set[str]:
    names: set[str] = set()
    if isinstance(stmt, ast.AnnAssign):
        if isinstance(stmt.target, ast.Name):
            names.add(stmt.target.id)
        return names
    for target in stmt.targets:
        for sub in ast.walk(target):
            if isinstance(sub, ast.Name):
                names.add(sub.id)
    return names


def _analyze_conftest(
    raw_bytes: bytes | None,
    lowered_markers: tuple[str, ...],
    *,
    inherited_pg_fixtures: frozenset[str] = frozenset(),
) -> tuple[bool, frozenset[str]]:
    """Inspect a `conftest.py` blob and return `(forces_all_pg, pg_fixture_names)`.

    Fail-closed: unreadable/unparseable conftest, unprotected top-level PG side effects,
    unguarded PG pytest hooks, or any autouse PG fixture force the entire subtree to PG.
    Env/config-gated lifecycle hooks and module-level constants/dataclasses used only by
    non-autouse PG fixtures do not force non-PG sibling tests into PG.
    """
    if raw_bytes is None:
        return True, frozenset()
    try:
        source = raw_bytes.decode("utf-8")
        tree = ast.parse(source)
    except (UnicodeDecodeError, SyntaxError, ValueError, RecursionError):
        return True, frozenset()

    tokens = _extract_code_tokens(source, tree)
    if tokens is None:
        return True, frozenset()

    pg_symbols: set[str] = set()
    helpers: list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef, set[str]]] = []
    hooks: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    # Fixture metadata: name -> (autouse, direct_pg_hit, param_and_ref_deps, body_refs)
    fixtures: dict[str, tuple[bool, bool, set[str], set[str]]] = {}

    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                bound = alias.asname or alias.name.split(".", 1)[0]
                if _code_has_marker(alias.name, lowered_markers) or _code_has_marker(bound, lowered_markers):
                    pg_symbols.add(bound)
            continue
        if isinstance(stmt, ast.ImportFrom):
            mod = stmt.module or ""
            mod_hit = _code_has_marker(mod, lowered_markers)
            for alias in stmt.names:
                if alias.name == "*":
                    if mod_hit:
                        return True, frozenset()
                    continue
                bound = alias.asname or alias.name
                if mod_hit or _code_has_marker(alias.name, lowered_markers) or _code_has_marker(bound, lowered_markers):
                    pg_symbols.add(bound)
            continue
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            stmt_txt = _tokens_text(tokens, start_line=stmt.lineno, end_line=stmt.end_lineno)
            rhs = stmt.value
            hits_pg = _code_has_marker(stmt_txt, lowered_markers) or (
                rhs is not None and bool(_referenced_names(rhs) & pg_symbols)
            )
            if _is_pure_constant_expr(rhs):
                if hits_pg:
                    pg_symbols.update(_assign_target_names(stmt))
                continue
            if hits_pg:
                return True, frozenset()
            continue
        if isinstance(stmt, ast.ClassDef):
            if _class_has_executable_pg_side_effect(stmt, tokens, lowered_markers, pg_symbols):
                return True, frozenset()
            cls_txt = _tokens_text(tokens, start_line=stmt.lineno, end_line=stmt.end_lineno)
            if _code_has_marker(cls_txt, lowered_markers) or bool(_referenced_names(stmt) & pg_symbols):
                pg_symbols.add(stmt.name)
            continue
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            matched_fix = False
            autouse = False
            fix_name = stmt.name
            for dec in stmt.decorator_list:
                is_fix, dec_auto, dec_name = _is_pytest_fixture_decorator(dec)
                if is_fix:
                    matched_fix = True
                    autouse = autouse or dec_auto
                    if dec_name:
                        fix_name = dec_name
            if matched_fix:
                body_txt = _tokens_text(tokens, start_line=stmt.lineno, end_line=stmt.end_lineno)
                direct_hit = _code_has_marker(body_txt, lowered_markers)
                ref_names, dyn = _extract_usefixtures_and_dynamic(stmt)
                if dyn:
                    direct_hit = True
                deps = _func_param_names(stmt) | ref_names
                body_refs = _referenced_names(stmt)
                prev = fixtures.get(fix_name)
                if prev is not None:
                    fixtures[fix_name] = (
                        prev[0] or autouse,
                        prev[1] or direct_hit,
                        prev[2] | deps,
                        prev[3] | body_refs,
                    )
                else:
                    fixtures[fix_name] = (autouse, direct_hit, deps, body_refs)
                continue
            if stmt.name in _PYTEST_HOOK_NAMES:
                hooks.append(stmt)
                continue
            fn_txt = _tokens_text(tokens, start_line=stmt.lineno, end_line=stmt.end_lineno)
            if _code_has_marker(fn_txt, lowered_markers):
                pg_symbols.add(stmt.name)
            helpers.append((stmt.name, stmt, _referenced_names(stmt)))
            continue
        stmt_txt = _tokens_text(tokens, start_line=stmt.lineno, end_line=stmt.end_lineno)
        if _code_has_marker(stmt_txt, lowered_markers) or bool(_referenced_names(stmt) & pg_symbols):
            return True, frozenset()

    # Propagate PG symbols across helper functions inside conftest.py.
    changed = True
    while changed:
        changed = False
        for name, _, refs in helpers:
            if name not in pg_symbols and (refs & pg_symbols):
                pg_symbols.add(name)
                changed = True

    # Enforce env/config early-return guard on every pytest hook touching PG signals.
    for hook in hooks:
        hook_txt = _tokens_text(tokens, start_line=hook.lineno, end_line=hook.end_lineno)
        if _code_has_marker(hook_txt, lowered_markers) or bool(_referenced_names(hook) & pg_symbols):
            if not _hook_has_env_or_config_guard(hook, tokens, lowered_markers, pg_symbols):
                return True, frozenset()

    # Propagate PG fixture names from inherited conftest fixtures + direct hits + helper references.
    pg_names: set[str] = set(inherited_pg_fixtures)
    for name, (_, hit, _, body_refs) in fixtures.items():
        if hit or (body_refs & pg_symbols):
            pg_names.add(name)

    changed = True
    while changed:
        changed = False
        for name, (_, _, deps, _) in fixtures.items():
            if name not in pg_names and (deps & pg_names):
                pg_names.add(name)
                changed = True

    for name, (autouse, _, _, _) in fixtures.items():
        if autouse and name in pg_names:
            return True, frozenset(pg_names)
    return False, frozenset(pg_names)


def _test_tree_uses_fixtures(tree: ast.AST, pg_fixtures: frozenset[str]) -> bool:
    """Return True if `tree` references any fixture in `pg_fixtures` or uses dynamic fixtures."""
    refs, dynamic = _extract_usefixtures_and_dynamic(tree)
    if dynamic or (pg_fixtures and (refs & pg_fixtures)):
        return True
    if not pg_fixtures:
        return False
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if _func_param_names(node) & pg_fixtures:
                return True
    return False


def _ancestor_conftest_paths(path: str) -> tuple[str, ...]:
    """Return ancestor `conftest.py` paths ordered from outermost root to nearest directory."""
    parents = list(PurePosixPath(path).parents)
    parents.reverse()
    out: list[str] = []
    for parent in parents:
        cand = (parent / "conftest.py").as_posix()
        if cand not in out:
            out.append(cand)
    return tuple(out)


def _exact_module_path(
    base_dir: PurePosixPath,
    module_parts: Sequence[str],
    known_py_files: frozenset[str],
) -> str | None:
    """Resolve `module_parts` relative to `base_dir` to an exact `.py` or package `__init__.py` file."""
    if not module_parts or any(not p or p in (".", "..") for p in module_parts):
        return None
    target = PurePosixPath(*module_parts) if str(base_dir) in ("", ".") else base_dir.joinpath(*module_parts)
    py_cand = f"{target.as_posix()}.py"
    if py_cand in known_py_files:
        return py_cand
    init_cand = f"{target.as_posix()}/__init__.py"
    if init_cand in known_py_files:
        return init_cand
    return None


def _resolve_direct_local_imports(
    current_path: str,
    tree: ast.AST,
    known_py_files: frozenset[str],
    test_roots: tuple[str, ...],
) -> dict[str, set[str] | None] | None:
    """Map directly imported in-repo test/helper `.py` paths to imported symbol names (None = whole module).

    Returns `None` (fail-closed) if `tree` contains a dynamic `__import__` / `import_module` call.
    """
    current_dir = PurePosixPath(current_path).parent
    current_parts = () if str(current_dir) in ("", ".") else current_dir.parts
    local_bases = _candidate_absolute_bases(current_path, test_roots)
    repo_root = PurePosixPath(".")
    stdlib = sys.stdlib_module_names
    imports: dict[str, set[str] | None] = {}

    def _merge(dep_path: str, names: set[str] | None) -> None:
        if dep_path == current_path:
            return
        if dep_path not in imports:
            imports[dep_path] = None if names is None else set(names)
            return
        if imports[dep_path] is None or names is None:
            imports[dep_path] = None
        else:
            imports[dep_path].update(names)

    def _resolve_abs(dotted: str, names: Sequence[str] | None) -> None:
        parts = tuple(p for p in dotted.split(".") if p)
        if not parts:
            return
        bases = [repo_root] + ([] if parts[0] in stdlib else local_bases)
        for base in bases:
            mod_hit = _exact_module_path(base, parts, known_py_files)
            if mod_hit:
                if names is None or "*" in names:
                    _merge(mod_hit, None)
                else:
                    sym_names: set[str] = set()
                    for n in names:
                        sub_hit = _exact_module_path(base, (*parts, n), known_py_files)
                        if sub_hit:
                            _merge(sub_hit, None)
                        else:
                            sym_names.add(n)
                    if sym_names:
                        _merge(mod_hit, sym_names)
            elif names:
                for n in names:
                    if n == "*":
                        continue
                    sub_hit = _exact_module_path(base, (*parts, n), known_py_files)
                    if sub_hit:
                        _merge(sub_hit, None)

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            is_dyn = (
                (isinstance(func, ast.Name) and func.id in ("__import__", "import_module"))
                or (isinstance(func, ast.Attribute) and func.attr == "import_module")
            )
            if is_dyn:
                arg0 = node.args[0] if node.args else None
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str) and arg0.value.strip():
                    _resolve_abs(arg0.value.strip(), None)
                    continue
                return None  # Dynamic runtime import cannot be verified statically -> fail-closed.
        elif isinstance(node, ast.Import):
            for alias in node.names:
                _resolve_abs(alias.name, None)
        elif isinstance(node, ast.ImportFrom):
            alias_names = [a.name for a in node.names]
            if node.level == 0:
                if node.module:
                    _resolve_abs(node.module, alias_names)
            else:
                up = node.level - 1
                if up > len(current_parts):
                    continue
                base_parts = current_parts[: len(current_parts) - up]
                base = PurePosixPath(*base_parts) if base_parts else repo_root
                mod_parts = tuple(p for p in (node.module or "").split(".") if p)
                if mod_parts:
                    mod_hit = _exact_module_path(base, mod_parts, known_py_files)
                    if mod_hit:
                        if "*" in alias_names:
                            _merge(mod_hit, None)
                        else:
                            sym_names = set()
                            for n in alias_names:
                                sub_hit = _exact_module_path(base, (*mod_parts, n), known_py_files)
                                if sub_hit:
                                    _merge(sub_hit, None)
                                else:
                                    sym_names.add(n)
                            if sym_names:
                                _merge(mod_hit, sym_names)
                else:
                    for n in alias_names:
                        if n == "*":
                            continue
                        sub_hit = _exact_module_path(base, (n,), known_py_files)
                        if sub_hit:
                            _merge(sub_hit, None)
    return imports


def _module_symbols_need_pg(
    raw_bytes: bytes | None,
    imported_names: set[str] | None,
    lowered_markers: tuple[str, ...],
    pg_fixtures: frozenset[str],
) -> bool:
    """Return True if a directly imported local helper module (or its imported symbols) touches PG."""
    if raw_bytes is None:
        return True
    try:
        source = raw_bytes.decode("utf-8")
        tree = ast.parse(source)
    except (UnicodeDecodeError, SyntaxError, ValueError, RecursionError):
        return True
    tokens = _extract_code_tokens(source, tree)
    if tokens is None:
        return True

    if imported_names is None:
        code = _tokens_text(tokens)
        return _code_has_marker(code, lowered_markers) or _test_tree_uses_fixtures(tree, pg_fixtures)

    pg_symbols: set[str] = set()
    defined_names: set[str] = set()
    defs: list[tuple[str, set[str]]] = []

    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                bound = alias.asname or alias.name.split(".", 1)[0]
                defined_names.add(bound)
                if _code_has_marker(alias.name, lowered_markers) or _code_has_marker(bound, lowered_markers):
                    pg_symbols.add(bound)
            continue
        if isinstance(stmt, ast.ImportFrom):
            mod = stmt.module or ""
            mod_hit = _code_has_marker(mod, lowered_markers)
            for alias in stmt.names:
                if alias.name == "*":
                    if mod_hit:
                        return True
                    continue
                bound = alias.asname or alias.name
                defined_names.add(bound)
                if mod_hit or _code_has_marker(alias.name, lowered_markers) or _code_has_marker(bound, lowered_markers):
                    pg_symbols.add(bound)
            continue
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            targets = _assign_target_names(stmt)
            defined_names.update(targets)
            stmt_txt = _tokens_text(tokens, start_line=stmt.lineno, end_line=stmt.end_lineno)
            rhs = stmt.value
            hits = _code_has_marker(stmt_txt, lowered_markers) or (
                rhs is not None and bool(_referenced_names(rhs) & pg_symbols)
            )
            if _is_pure_constant_expr(rhs):
                if hits:
                    pg_symbols.update(targets)
                continue
            if hits:
                return True
            continue
        if isinstance(stmt, ast.ClassDef):
            defined_names.add(stmt.name)
            if _class_has_executable_pg_side_effect(stmt, tokens, lowered_markers, pg_symbols):
                return True
            cls_txt = _tokens_text(tokens, start_line=stmt.lineno, end_line=stmt.end_lineno)
            if _code_has_marker(cls_txt, lowered_markers) or _test_tree_uses_fixtures(stmt, pg_fixtures):
                pg_symbols.add(stmt.name)
            defs.append((stmt.name, _referenced_names(stmt)))
            continue
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defined_names.add(stmt.name)
            fn_txt = _tokens_text(tokens, start_line=stmt.lineno, end_line=stmt.end_lineno)
            if _code_has_marker(fn_txt, lowered_markers) or _test_tree_uses_fixtures(stmt, pg_fixtures):
                pg_symbols.add(stmt.name)
            defs.append((stmt.name, _referenced_names(stmt)))
            continue
        stmt_txt = _tokens_text(tokens, start_line=stmt.lineno, end_line=stmt.end_lineno)
        if _code_has_marker(stmt_txt, lowered_markers) or bool(_referenced_names(stmt) & pg_symbols):
            return True

    changed = True
    while changed:
        changed = False
        for name, refs in defs:
            if name not in pg_symbols and (refs & pg_symbols):
                pg_symbols.add(name)
                changed = True

    for name in imported_names:
        if name in pg_symbols:
            return True
        if name not in defined_names:
            # Unknown / dynamically exported symbol -> fall back to scanning whole module.
            return _code_has_marker(_tokens_text(tokens), lowered_markers)
    return False


def partition_integration_tests_for_pg(
    repo_path: Path | None,
    commit_sha: str,
    integration_tests: Sequence[str],
    *,
    markers: Sequence[str] = DEFAULT_PG_INTEGRATION_MARKERS,
    test_roots: tuple[str, ...] = (),
    pg_url_env: str = "DATABASE_URL",
    migration_prefixes: tuple[str, ...] = (),
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Split targeted integration tests into `(pg_tests, nopg_tests)` with strict fail-closed semantics.

    Any file that matches a PG marker (ignoring comments/docstrings), uses a PG fixture from
    ancestor `conftest.py` files, imports a PG helper, carries an explicit `_pg.py`/`_postgres.py`
    suffix, resides under a migration directory, has dynamic imports/fixtures, or cannot be
    read/parsed from Git remains in `pg_tests`.
    """
    ordered = tuple(dict.fromkeys(integration_tests))
    if not ordered:
        return (), ()
    if (
        repo_path is None
        or not repo_path.exists()
        or not commit_sha
        or commit_sha.startswith("-")
    ):
        return ordered, ()

    raw_markers: list[str] = [str(m).strip() for m in markers if str(m).strip()]
    if pg_url_env and pg_url_env.strip():
        raw_markers.append(pg_url_env.strip())
    norm_mig_prefixes: list[str] = []
    for mp in migration_prefixes:
        clean = str(mp).strip("/")
        if clean:
            norm_mig_prefixes.append(f"{clean}/")
            raw_markers.append(clean if "/" in clean else f"{clean}/")
    lowered_markers = tuple(dict.fromkeys(m.casefold() for m in raw_markers if m))
    if not lowered_markers:
        return ordered, ()

    eff_roots = tuple(dict.fromkeys((*(r.strip("/") for r in test_roots if r and r.strip("/")), "tests")))
    known_py = _list_repo_py_files(repo_path, commit_sha, (*eff_roots, *ordered))
    if not known_py:
        return ordered, ()

    # Collect existing ancestor conftests for all candidate tests in one batch read.
    conftests_by_test: dict[str, tuple[str, ...]] = {}
    initial_blobs_needed: set[str] = set()
    pre_pg: set[str] = set()
    for test_path in ordered:
        p = PurePosixPath(test_path)
        if (
            any(test_path.startswith(mp) for mp in norm_mig_prefixes)
            or any(seg.casefold() in ("alembic", "migrations") for seg in p.parts[:-1])
            or _PG_TEST_FILENAME_RE.search(p.name)
        ):
            pre_pg.add(test_path)
            continue
        ancestors = tuple(c for c in _ancestor_conftest_paths(test_path) if c in known_py)
        conftests_by_test[test_path] = ancestors
        initial_blobs_needed.add(test_path)
        initial_blobs_needed.update(ancestors)

    blobs = _batch_read_git_blobs(repo_path, commit_sha, sorted(initial_blobs_needed & known_py))

    # Evaluate ancestor conftest chains from root down, propagating parent PG fixtures.
    chain_cache: dict[tuple[str, ...], tuple[bool, frozenset[str]]] = {(): (False, frozenset())}

    def _eval_conftest_chain(chain: tuple[str, ...]) -> tuple[bool, frozenset[str]]:
        if chain in chain_cache:
            return chain_cache[chain]
        parent_forces, parent_fixtures = _eval_conftest_chain(chain[:-1])
        if parent_forces:
            res: tuple[bool, frozenset[str]] = (True, parent_fixtures)
            chain_cache[chain] = res
            return res
        forces, fixtures = _analyze_conftest(
            blobs.get(chain[-1]), lowered_markers, inherited_pg_fixtures=parent_fixtures,
        )
        res = (forces, fixtures)
        chain_cache[chain] = res
        return res

    # First pass: inspect test files directly and collect direct local helper imports.
    direct_imports_by_test: dict[str, dict[str, set[str] | None]] = {}
    conftest_fixtures_by_test: dict[str, frozenset[str]] = {}
    helper_paths_needed: set[str] = set()
    decided_pg: set[str] = set(pre_pg)

    for test_path in ordered:
        if test_path in decided_pg:
            continue
        forces_all, pg_fixtures = _eval_conftest_chain(conftests_by_test[test_path])
        if forces_all:
            decided_pg.add(test_path)
            continue
        conftest_fixtures_by_test[test_path] = pg_fixtures

        raw = blobs.get(test_path)
        if raw is None:
            decided_pg.add(test_path)
            continue
        try:
            source = raw.decode("utf-8")
            tree = ast.parse(source)
        except (UnicodeDecodeError, SyntaxError, ValueError, RecursionError):
            decided_pg.add(test_path)
            continue
        tokens = _extract_code_tokens(source, tree)
        if tokens is None:
            decided_pg.add(test_path)
            continue
        if _code_has_marker(_tokens_text(tokens), lowered_markers) or _test_tree_uses_fixtures(tree, pg_fixtures):
            decided_pg.add(test_path)
            continue

        direct_imports = _resolve_direct_local_imports(test_path, tree, known_py, eff_roots)
        if direct_imports is None:
            decided_pg.add(test_path)
            continue
        direct_imports_by_test[test_path] = direct_imports
        for dep_path in direct_imports:
            if dep_path not in blobs and PurePosixPath(dep_path).name != "conftest.py":
                helper_paths_needed.add(dep_path)

    if helper_paths_needed:
        blobs.update(_batch_read_git_blobs(repo_path, commit_sha, sorted(helper_paths_needed & known_py)))

    pg_tests: list[str] = []
    nopg_tests: list[str] = []
    for test_path in ordered:
        if test_path in decided_pg:
            pg_tests.append(test_path)
            continue
        pg_fixtures = conftest_fixtures_by_test[test_path]
        needs_pg = False
        for dep_path, imported_names in direct_imports_by_test.get(test_path, {}).items():
            if PurePosixPath(dep_path).name == "conftest.py":
                # Ancestor conftests are already evaluated via `_eval_conftest_chain`; if a test
                # directly imports a PG fixture symbol from a conftest, catch it via `pg_fixtures`.
                if imported_names is not None and (imported_names & pg_fixtures):
                    needs_pg = True
                    break
                continue
            if _module_symbols_need_pg(blobs.get(dep_path), imported_names, lowered_markers, pg_fixtures):
                needs_pg = True
                break
        if needs_pg:
            pg_tests.append(test_path)
        else:
            nopg_tests.append(test_path)

    return tuple(pg_tests), tuple(nopg_tests)


def plan_integration_nopg_split(
    *,
    repo: Path | None,
    commit_sha: str,
    targeted_integration_tests: tuple[str, ...],
    markers: tuple[str, ...],
    test_roots: tuple[str, ...],
    pg_url_env: str,
    migration_prefixes: tuple[str, ...],
    vcfg: dict[str, Any],
    raw_lane_cmds: dict[str, list[str]],
    broad_args: frozenset[str],
    executor: str,
    fast_prefix: list[str],
    integ_prefix: list[str],
    default_integ_cmd: list[str],
    strip_broad: Any,
    docker_prefix: Any,
    targeted_pytest: Any,
    clamp_integ_xdist: Any,
) -> tuple[tuple[str, ...] | None, tuple[str, ...], list[str], list[str], list[str]]:
    """Split targeted integration tests into PG and non-PG lanes and build their commands."""
    pg_tests, nopg_tests = partition_integration_tests_for_pg(
        repo,
        commit_sha,
        targeted_integration_tests,
        markers=markers,
        test_roots=test_roots,
        pg_url_env=pg_url_env,
        migration_prefixes=migration_prefixes,
    )
    if not nopg_tests:
        return pg_tests, (), default_integ_cmd, [], []
    integ_cmd = [*clamp_integ_xdist(integ_prefix, len(pg_tests)), *pg_tests] if pg_tests else []
    if vcfg.get("pytest_integration_nopg_argv"):
        nopg_prefix = [str(a) for a in vcfg["pytest_integration_nopg_argv"]]
        if executor == "docker_host":
            nopg_prefix = docker_prefix(nopg_prefix)
    elif "integration-nopg" in raw_lane_cmds:
        nopg_prefix = strip_broad(raw_lane_cmds["integration-nopg"], broad_args)
        if executor == "docker_host":
            nopg_prefix = docker_prefix(nopg_prefix)
    else:
        nopg_prefix = list(fast_prefix)
    nopg_cmd = targeted_pytest(nopg_prefix, nopg_tests)
    reasons = [f"integration_nopg_split:pg={len(pg_tests)},nopg={len(nopg_tests)}"]
    return pg_tests, nopg_tests, integ_cmd, nopg_cmd, reasons


def existing_changed_python_files(
    repo_path: Path | None,
    commit_sha: str,
    changed_files: Sequence[str],
) -> tuple[str, ...]:
    """Return sorted changed `.py` files that actually exist in `commit_sha` (skipping deletions)."""
    py_files = tuple(sorted({p for p in changed_files if p.endswith(".py")}))
    if not py_files:
        return ()
    if repo_path is None or not repo_path.exists() or not commit_sha or commit_sha.startswith("-"):
        return py_files
    try:
        raw = subprocess.check_output(
            ["git", "-C", str(repo_path), "ls-tree", "-z", "--name-only", commit_sha, "--", *py_files],
            stderr=subprocess.DEVNULL,
            timeout=15.0,
        )
    except (OSError, subprocess.SubprocessError):
        return py_files
    present = {p for p in raw.decode("utf-8", errors="surrogateescape").split("\0") if p}
    return tuple(sorted(p for p in py_files if p in present))


def _existing_lint_config_files(repo_path: Path | None, commit_sha: str) -> tuple[str, ...]:
    if repo_path is None or not repo_path.exists() or not commit_sha or commit_sha.startswith("-"):
        return ()
    try:
        raw = subprocess.check_output(
            [
                "git",
                "-C",
                str(repo_path),
                "ls-tree",
                "-z",
                "--name-only",
                commit_sha,
                "--",
                *_LINT_CONFIG_CANDIDATES,
            ],
            stderr=subprocess.DEVNULL,
            timeout=15.0,
        )
    except (OSError, subprocess.SubprocessError):
        return ()
    return tuple(sorted(p for p in raw.decode("utf-8", errors="surrogateescape").split("\0") if p))


def build_incremental_lint_command(
    *,
    lint_argv: tuple[str, ...],
    repo_path: Path | None,
    commit_sha: str,
    changed_files: Sequence[str],
    vcfg: dict[str, Any],
    default_timeout: float,
    lane_timeouts: dict[str, float],
    lane_images: dict[str, str],
    base_lane_res: dict[str, Any],
    mode_lane_res: dict[str, Any],
    raw_lane_stages: dict[str, Any],
) -> CheckCommand | None:
    """Build a lightweight stage-0 `lint` CheckCommand for changed existing `.py` files."""
    if not lint_argv:
        return None
    py_targets = existing_changed_python_files(repo_path, commit_sha, changed_files)
    if not py_targets:
        return None

    res_cfg: dict[str, Any] = {}
    if isinstance(base_lane_res.get("lint"), dict):
        res_cfg.update(base_lane_res["lint"])
    if isinstance(mode_lane_res.get("lint"), dict):
        res_cfg.update(mode_lane_res["lint"])

    extra_configs = _existing_lint_config_files(repo_path, commit_sha)
    input_paths = tuple(sorted({*py_targets, "pyproject.toml", *extra_configs}))
    stage = (
        max(0, int(raw_lane_stages["lint"]))
        if "lint" in raw_lane_stages and raw_lane_stages["lint"] is not None
        else 0
    )
    return CheckCommand(
        name="lint",
        argv=(*lint_argv, *py_targets),
        timeout_seconds=lane_timeouts.get("lint", default_timeout),
        cwd_rel=".",
        stage=stage,
        docker_image=lane_images.get("lint"),
        input_paths=input_paths,
        needs_postgres=False,
        tmpfs_size=res_cfg.get("tmpfs_size") or vcfg.get("tmpfs_size") or CheckCommand.tmpfs_size,
        cpus=str(res_cfg["cpus"]) if res_cfg.get("cpus") is not None else None,
        memory=str(res_cfg["memory"]) if res_cfg.get("memory") is not None else None,
        pids_limit=int(res_cfg["pids_limit"]) if res_cfg.get("pids_limit") is not None else None,
    )


def assemble_monorepo_commands(
    *,
    lanes: Sequence[str],
    lane_cmds: dict[str, list[str]],
    lane_inputs: dict[str, tuple[str, ...]],
    lane_images: dict[str, str],
    lane_timeouts: dict[str, float],
    default_timeout: float,
    base_lane_res: dict[str, Any],
    mode_lane_res: dict[str, Any],
    raw_lane_stages: dict[str, Any],
    fail_fast: bool,
    executor: str,
    pythonpath: str,
    frontend_cwd: str,
    pg_url_env: str,
    pg_url_scheme: str,
    default_tmpfs_size: str | None,
    lint_cmd: CheckCommand | None = None,
) -> list[CheckCommand]:
    """Assemble ordered `CheckCommand` entries for monorepo lanes including `integration-nopg` & `lint`."""
    active_lanes = [lane for lane in lanes if lane_cmds.get(lane)]
    has_prereq_lane = any(lane != "integration" for lane in active_lanes) or (lint_cmd is not None)
    commands: list[CheckCommand] = []
    for name in lanes:
        lane = "fast" if name.startswith(("fast-domain-", "fast-shard-")) else name
        argv = lane_cmds.get(name)
        if not argv:
            continue
        is_nopg = lane == "integration-nopg"
        py_env = (
            {"PYTHONPATH": pythonpath}
            if lane in ("fast", "integration", "integration-nopg", "governance") and executor == "docker_host"
            else {}
        )
        res_cfg: dict[str, Any] = {}
        fallback_lane = "fast" if is_nopg else None
        if fallback_lane:
            if isinstance(base_lane_res.get(fallback_lane), dict):
                res_cfg.update(base_lane_res[fallback_lane])
            if isinstance(mode_lane_res.get(fallback_lane), dict):
                res_cfg.update(mode_lane_res[fallback_lane])
        if isinstance(base_lane_res.get(lane), dict):
            res_cfg.update(base_lane_res[lane])
        if isinstance(mode_lane_res.get(lane), dict):
            res_cfg.update(mode_lane_res[lane])

        if lane in lane_timeouts:
            lane_timeout = lane_timeouts[lane]
        elif fallback_lane and fallback_lane in lane_timeouts:
            lane_timeout = lane_timeouts[fallback_lane]
        else:
            lane_timeout = default_timeout

        lane_image = lane_images.get(lane)
        if lane_image is None and fallback_lane:
            lane_image = lane_images.get(fallback_lane)

        configured_stage = raw_lane_stages.get(name)
        if configured_stage is None:
            configured_stage = raw_lane_stages.get(lane)
        if configured_stage is not None:
            lane_stage = max(0, int(configured_stage))
        elif fail_fast and lane == "integration" and has_prereq_lane:
            # Gate heavy PG integration behind fast/governance/nopg/lint stage when fail_fast is enabled
            lane_stage = 1
        else:
            lane_stage = 0

        commands.append(
            CheckCommand(
                name=name,
                argv=tuple(str(a) for a in argv),
                timeout_seconds=lane_timeout,
                env=py_env,
                cwd_rel=(frontend_cwd or ".") if lane == "frontend" else ".",
                stage=lane_stage,
                docker_image=lane_image,
                input_paths=lane_inputs.get(name, ()),
                needs_postgres=(lane == "integration"),
                pg_url_env=pg_url_env,
                pg_url_scheme=pg_url_scheme,
                tmpfs_size=res_cfg.get("tmpfs_size") or default_tmpfs_size or CheckCommand.tmpfs_size,
                cpus=str(res_cfg["cpus"]) if res_cfg.get("cpus") is not None else None,
                memory=str(res_cfg["memory"]) if res_cfg.get("memory") is not None else None,
                pids_limit=int(res_cfg["pids_limit"]) if res_cfg.get("pids_limit") is not None else None,
                pg_cpus=str(res_cfg["pg_cpus"]) if res_cfg.get("pg_cpus") is not None else None,
                pg_memory=str(res_cfg["pg_memory"]) if res_cfg.get("pg_memory") is not None else None,
                pg_tmpfs_size=str(res_cfg["pg_tmpfs_size"]) if res_cfg.get("pg_tmpfs_size") is not None else None,
                pg_shm_size=str(res_cfg["pg_shm_size"]) if res_cfg.get("pg_shm_size") is not None else None,
                pg_max_connections=(
                    int(res_cfg["pg_max_connections"]) if res_cfg.get("pg_max_connections") is not None else None
                ),
            )
        )
    if lint_cmd is not None and not any(c.name == lint_cmd.name for c in commands):
        commands.append(lint_cmd)
    return commands
