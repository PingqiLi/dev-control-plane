"""Track reachable pytest fixtures and helpers as test imports are discovered."""

from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Iterator

_Function = ast.FunctionDef | ast.AsyncFunctionDef


def extract_pytest_plugins(node: ast.Assign | ast.AnnAssign | ast.AugAssign) -> list[str] | None:
    """Return plugin imports, or None for a dynamic declaration."""
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    expr = node.value
    if expr is None or not any(
        isinstance(t, ast.Name) and t.id == "pytest_plugins" for t in targets
    ):
        return []
    items = expr.elts if isinstance(expr, (ast.List, ast.Tuple)) else [expr]
    values = []
    for item in items:
        if not isinstance(item, ast.Constant) or not isinstance(item.value, str):
            return None
        values.append(item.value)
    return values


def _name(expr: ast.expr) -> str | None:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return None


def _fixture(fn: _Function) -> tuple[str | None, bool]:
    """Return the registered name and whether the fixture must always be scanned."""
    for decorator in fn.decorator_list:
        if isinstance(decorator, ast.Call):
            if _name(decorator.func) != "fixture":
                continue
            name = fn.name
            for kw in decorator.keywords:
                if kw.arg is None:
                    return name, True
                if kw.arg == "autouse" and not (
                    isinstance(kw.value, ast.Constant) and kw.value.value is False
                ):
                    return name, True
                if kw.arg == "name":
                    if not isinstance(kw.value, ast.Constant) or not isinstance(kw.value.value, str):
                        return name, True
                    name = kw.value.value
            return name, False
        if _name(decorator) == "fixture":
            return fn.name, False
    return None, False


def _lookup(node: ast.Call) -> list[str] | None:
    """A non-literal lookup can activate any fixture, even in a deferred body."""
    if _name(node.func) not in ("getfixturevalue", "usefixtures"):
        return []
    if any(kw.arg is None for kw in node.keywords):
        return None
    names = []
    for arg in (*node.args, *(kw.value for kw in node.keywords)):
        if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str):
            return None
        names.append(arg.value)
    return names


class ConftestScope:
    """Keep deferred definitions across BFS levels so later helpers can activate them."""

    def __init__(self) -> None:
        self.full = False
        self.requested: set[str] = set()
        self.imported: set[str] = set()
        self.references: dict[str, set[str]] = defaultdict(set)
        self.pending: dict[str, dict[_Function | ast.ClassDef, str | None]] = {}
        self.active: dict[str, list[ast.stmt]] = defaultdict(list)

    def observe(self, tree: ast.AST, path: str = "") -> None:
        """Collect requests from a test, imported helper, or kept conftest statement."""
        if self.full:
            return
        for node in ast.walk(tree):
            if isinstance(node, _Function):
                if node.name.startswith("test_") or _fixture(node)[0] is not None:
                    args = node.args
                    self.requested.update(
                        a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)
                    )
            elif isinstance(node, ast.Call):
                names = _lookup(node)
                if names is None:
                    self.full = True
                else:
                    self.requested.update(names)
            elif isinstance(node, ast.ImportFrom):
                if (node.module or "").split(".")[-1] == "conftest":
                    for alias in node.names:
                        if alias.name == "*":
                            self.full = True
                        self.imported.add(alias.name)
                elif any(alias.name == "conftest" for alias in node.names):
                    self.full = True
            elif isinstance(node, ast.Import):
                if any(alias.name.split(".")[-1] == "conftest" for alias in node.names):
                    self.full = True
            elif path and isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                # ast.walk also visits the base of each attribute chain.
                self.references[path].add(node.id)

    def add(self, path: str, tree: ast.Module) -> None:
        """Defer only definitions. Dynamic lookups anywhere invalidate pruning."""
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if _name(node.func) in ("exec", "eval") or _lookup(node) is None:
                    self.full = True
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                if extract_pytest_plugins(node) is None:
                    self.full = True

        deferred = self.pending[path] = {}
        for stmt in tree.body:
            if isinstance(stmt, _Function):
                name, always = _fixture(stmt)
                if not always and not stmt.name.startswith("pytest_"):
                    deferred[stmt] = name
                    continue
            elif isinstance(stmt, ast.ClassDef):
                deferred[stmt] = None
                continue
            self.active[path].append(stmt)
            self.observe(stmt, path)

    def take_active(self, *, full: bool = False) -> Iterator[tuple[str, ast.Module]]:
        """Close over all ancestors and emit each reachable statement only once."""
        self.full |= full
        changed = True
        while changed:
            changed = False
            for path, deferred in self.pending.items():
                for stmt, name in list(deferred.items()):
                    if (
                        self.full
                        or name in self.requested
                        or stmt.name in self.imported
                        or stmt.name in self.references[path]
                    ):
                        del deferred[stmt]
                        self.active[path].append(stmt)
                        self.observe(stmt, path)
                        changed = True
        for path, body in self.active.items():
            body.sort(key=lambda stmt: stmt.lineno)
            yield path, ast.Module(body=body, type_ignores=[])
        self.active.clear()
