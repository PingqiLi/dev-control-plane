"""Git snapshot queries for targeted Python test selection."""

from __future__ import annotations

import ast
import re
import subprocess
from collections.abc import Sequence
from pathlib import Path

from .python_test_inputs import _batch_read_git_blobs


def import_patterns(module: str) -> list[str]:
    """POSIX ERE candidates for dotted imports and imports from the parent package."""
    start = r"(^|[:;])[[:space:]]*"
    end = r"([.[:space:],:)#]|$)"
    preceding = r"([^#]*,[[:space:]]*)?"
    dotted = re.escape(module)
    patterns = [
        rf"{start}(from[[:space:]]+|import[[:space:]]+{preceding}){dotted}{end}",
    ]
    parent, _, name = module.rpartition(".")
    if parent:
        # Include multiline parenthesized lists for subsequent AST validation.
        patterns.append(
            rf"{start}from[[:space:]]+{re.escape(parent)}[[:space:]]+import"
            rf"([[:space:]]*\(|[[:space:]]+{preceding}{re.escape(name)}{end})"
        )
    return patterns


def _imports_module(source: bytes, modules: set[str]) -> bool:
    def matches(name: str) -> bool:
        return any(name == module or name.startswith(module + ".") for module in modules)

    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return True  # Keep the grep hit if this interpreter cannot parse the file.
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(matches(alias.name) for alias in node.names):
                return True
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            if matches(node.module) or any(f"{node.module}.{a.name}" in modules for a in node.names):
                return True
    return False


def confirm_imports(repo: Path, commit: str, paths: set[str], modules: set[str]) -> set[str]:
    """Reject strings, comments and unrelated names in grouped imports in one batch."""
    blobs = _batch_read_git_blobs(repo, commit, sorted(paths))
    return {p for p in paths if p not in blobs or _imports_module(blobs[p], modules)}


def target_blob_bytes(repo: Path, commit: str, targets: Sequence[str]) -> int:
    """Measure targeted files without reading their bodies or consulting a checkout."""
    paths = dict.fromkeys(targets)
    if not paths or not commit or any("\n" in s or "\r" in s for s in (commit, *paths)):
        return 0
    try:
        output = subprocess.check_output(
            ["git", "-C", str(repo), "cat-file", "--batch-check=%(objecttype) %(objectsize)"],
            input="".join(f"{commit}:{path}\n" for path in paths).encode(),
            stderr=subprocess.DEVNULL,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return 0
    return sum(int(size) for size in re.findall(rb"^blob ([0-9]+)$", output, re.MULTILINE))
