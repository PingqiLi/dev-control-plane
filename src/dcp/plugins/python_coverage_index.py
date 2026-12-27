"""Narrow static test discovery only for fully covered edits to indexed Git blobs."""

from __future__ import annotations

import ast
import json
import re
import subprocess
from collections.abc import Collection, Mapping
from pathlib import Path, PurePosixPath
from typing import Any

_OID = re.compile(r"[0-9a-fA-F]{40}")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def load_coverage_index(path_str: str | None) -> dict[str, Any] | None:
    if not path_str:
        return None
    try:
        index = json.loads(Path(path_str).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(index, dict) or not isinstance(index.get("files"), dict):
        return None
    version = index.get("version")
    return index if type(version) is int and version == 1 else None


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), *args], stderr=subprocess.DEVNULL, timeout=15,
    ).decode("utf-8")


def _check_ancestor(repo: Path, base: str, commit: str) -> None:
    if not isinstance(base, str) or not _OID.fullmatch(base):
        raise ValueError("invalid indexed commit")
    _git(repo, "merge-base", "--is-ancestor", base, commit)


def load_recently_changed_tests(
    repo_path: Path, indexed_commit_sha: str, commit_sha: str, known_tests: Collection[str],
) -> frozenset[str] | None:
    try:
        _check_ancestor(repo_path, indexed_commit_sha, commit_sha)
        paths = _git(repo_path, "diff", "--name-only", "-z", f"{indexed_commit_sha}..{commit_sha}")
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return frozenset(paths.split("\0")).intersection(known_tests)


def _line_owners(source: str) -> dict[int, str]:
    tree = ast.parse(source)
    for node in ast.walk(tree):
        match node:
            case ast.Name(id="__tablename__") | ast.Attribute(attr="__tablename__"):
                raise ValueError("schema module")
            case ast.FunctionDef(name="__getattr__") | ast.AsyncFunctionDef(name="__getattr__"):
                raise ValueError("dynamic namespace")
            case ast.Call(func=ast.Name(id=name) | ast.Attribute(value=ast.Name(id="builtins"), attr=name)):
                if name in {"globals", "locals", "exec", "eval"}:
                    raise ValueError("dynamic namespace")

    owners: dict[int, str] = {}

    def record(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef, key: str) -> None:
        start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
        for line in range(start, node.end_lineno + 1):
            owners[line] = key

    for node in tree.body:
        if isinstance(node, (*_FUNCTIONS, ast.ClassDef)):
            record(node, node.name)
        if isinstance(node, ast.ClassDef):
            for method in node.body:
                if isinstance(method, _FUNCTIONS):
                    record(method, f"{node.name}.{method.name}")
    return owners


def select_tests_from_coverage_index(
    repo_path: Path, commit_sha: str, src_path: str, index: Mapping[str, Any], *,
    known_tests: Collection[str], recently_changed_tests: Collection[str] = (),
) -> tuple[set[str], bool] | None:
    """Return covering tests and a successful-use flag. The caller retains recent direct importers."""
    name = PurePosixPath(src_path).name
    if name in {"__init__.py", "models.py"} or name.startswith("models_") or name.endswith("_models.py"):
        return None
    entry = index["files"].get(src_path)
    if not isinstance(entry, Mapping):
        return None
    old = entry.get("blob_sha")
    functions, lines = entry.get("functions"), entry.get("lines", {})
    if not isinstance(old, str) or not _OID.fullmatch(old):
        return None
    if not isinstance(functions, Mapping) or not isinstance(lines, Mapping):
        return None

    try:
        if "indexed_commit_sha" in index:
            base = index["indexed_commit_sha"]
            _check_ancestor(repo_path, base, commit_sha)
            if _git(repo_path, "rev-parse", "--verify", f"{base}:{src_path}").strip() != old.lower():
                return None
        new = _git(repo_path, "rev-parse", "--verify", f"{commit_sha}:{src_path}").strip()
        if old.lower() == new:
            return None
        _git(repo_path, "cat-file", "-e", old)
        before = _line_owners(_git(repo_path, "cat-file", "blob", old))
        after = _line_owners(_git(repo_path, "cat-file", "blob", new))
        if set(after.values()) - set(before.values()):
            return None  # Never narrow a newly introduced definition, even with a stale index key.
        diff = _git(repo_path, "diff", "-U0", "--no-color", "--no-ext-diff", "--no-textconv", old, new)
    except (OSError, subprocess.SubprocessError, ValueError, SyntaxError, RecursionError):
        return None

    tests: set[str] = set()
    for old_start, old_count, new_start, new_count in _HUNK.findall(diff):
        for owners, start, count in ((before, old_start, old_count), (after, new_start, new_count)):
            for lineno in range(int(start), int(start) + int(count or 1)):
                key = owners.get(lineno)
                if key is None:
                    return None
                # Line numbers in the index refer exclusively to the old blob.
                by_line = lines.get(str(lineno), []) if owners is before else []
                by_key = functions.get(key, [])
                if not isinstance(by_key, list) or not isinstance(by_line, list):
                    return None
                paths = by_key + by_line
                if not all(isinstance(p, str) for p in paths):
                    return None
                covered = {p for p in paths if p in known_tests}
                if not covered:
                    return None
                tests.update(covered)
    return (tests, True) if tests else None
