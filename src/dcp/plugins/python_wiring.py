"""Git-backed static Python wiring guard (orphan modules & hollow empty-literal kwargs)."""

from __future__ import annotations

import ast
import fnmatch
import os
import subprocess
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from ..core.errors import ValidationError

_WIRING_ENTRYPOINT_GLOBS: tuple[str, ...] = (
    "**/__init__.py",
    "**/__main__.py",
    "**/main.py",
    "**/cli.py",
    "**/app.py",
    "**/conftest.py",
    "**/wsgi.py",
    "**/asgi.py",
    "**/migrations/**",
    "**/*versions*/**",
)


def _tuple_override(vcfg: dict[str, Any], key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    val = vcfg.get(key)
    if val is None:
        return default
    if isinstance(val, str):
        return (val,) if val.strip() else ()
    if isinstance(val, (list, tuple, set)):
        return tuple(str(x) for x in val if str(x))
    return default


def _hollow_call_kwargs(source: bytes, path: str, forbidden: tuple[str, ...]) -> list[dict[str, Any]]:
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as exc:
        raise ValidationError(f"Cannot inspect Python wiring in {path}: {exc}") from exc

    findings: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        for kw in node.keywords:
            value = kw.value
            if kw.arg in forbidden and (
                (isinstance(value, ast.List) and not value.elts)
                or (isinstance(value, ast.Dict) and not value.keys)
            ):
                findings.append({"file": path, "line": kw.lineno, "kwarg": kw.arg})
    return findings


def inspect_python_wiring_in_git(
    repo_path: Path,
    commit_sha: str,
    changed_files: Sequence[str] = (),
    config: dict[str, Any] | None = None,
    *,
    base_sha: str | None = None,
) -> dict[str, Any]:
    """Check module references and configured call arguments against a committed tree or commit range.

    When `base_sha` is supplied, evaluates added/modified paths across `<base_sha>..<commit_sha>`
    via `git diff` so multi-commit `ff-only` merges cannot hide earlier commits behind a clean tip.
    """
    cfg = config or {}
    git = ["git", "-C", str(repo_path)]

    def prefixes(key: str, default: tuple[str, ...]) -> tuple[str, ...]:
        directories = (p.strip().removeprefix("./").strip("/") for p in _tuple_override(cfg, key, default))
        return tuple(p + "/" for p in directories if p)

    production = prefixes("production_prefixes", ("src/", "apps/", "domains/", "packages/", "services/"))
    excluded = prefixes("test_prefixes", ("tests/", "test/", "docs/", "scripts/"))
    hollow_paths = prefixes("hollow_kwarg_path_prefixes", production)
    exempt = _tuple_override(cfg, "entrypoint_exempt_globs", _WIRING_ENTRYPOINT_GLOBS)
    forbidden = tuple(str(x).strip() for x in (cfg.get("forbid_empty_literal_kwargs") or ()) if str(x).strip())

    def non_test(path: str) -> bool:
        return not (
            path.startswith(excluded) or "/tests/" in path or "/test_" in path or path.endswith("_test.py")
        )

    clean_base = str(base_sha).strip() if base_sha else ""

    def diff_paths(diff_filter: str) -> set[str]:
        if clean_base:
            output = subprocess.check_output([
                *git, "diff", "--name-only", "-z", f"--diff-filter={diff_filter}",
                "--end-of-options", clean_base, commit_sha, "--",
            ])
            return set(os.fsdecode(output).split("\0")[:-1])
        # --root includes the initial tree; a merge introduces only the delta from its first parent.
        output = subprocess.check_output([
            *git, "diff-tree", "--root", "--no-commit-id", "--name-only", "-z", "-r", "-m",
            "--first-parent", "--diff-merges=first-parent", f"--diff-filter={diff_filter}",
            "--end-of-options", commit_sha, "--",
        ])
        return set(os.fsdecode(output).split("\0")[:-1])

    touched = set(changed_files)
    checked = 0
    orphan_modules: list[dict[str, Any]] = []
    if bool(cfg.get("check_new_module_importers", True)):
        added = diff_paths("A")
        for path in sorted(added & touched if touched else added):
            if not (path.endswith(".py") and path.startswith(production) and non_test(path)):
                continue
            if any(fnmatch.fnmatchcase(path, pattern) for pattern in exempt):
                continue
            checked += 1
            stem = PurePosixPath(path).stem
            matches = subprocess.run(
                [*git, "grep", "-z", "-l", "-F", "-e", stem, "--end-of-options", commit_sha, "--"],
                stdout=subprocess.PIPE,
            )
            if matches.returncode != 1:  # git grep returns 1 for no matches.
                matches.check_returncode()
            callers = (hit.split(":", 1)[1] for hit in os.fsdecode(matches.stdout).split("\0") if hit)
            if not any(caller != path and non_test(caller) for caller in callers):
                orphan_modules.append({
                    "file": path,
                    "module_stem": stem,
                    "reason": "newly added production module has zero non-test references",
                })

    hollow_kwargs: list[dict[str, Any]] = []
    if forbidden:
        for path in sorted(touched or diff_paths("d")):
            if not (path.endswith(".py") and path.startswith(hollow_paths) and non_test(path)):
                continue
            blob = subprocess.run([*git, "show", "--end-of-options", f"{commit_sha}:{path}"], capture_output=True)
            if blob.returncode:
                # A supplied change list can include paths deleted in the resulting tree.
                if not subprocess.check_output([
                    *git, "--literal-pathspecs", "ls-tree", "--end-of-options", commit_sha, "--", path,
                ]):
                    continue
                blob.check_returncode()
            hollow_kwargs.extend(_hollow_call_kwargs(blob.stdout, path, forbidden))

    return {
        "ok": not orphan_modules and not hollow_kwargs,
        "commit_sha": commit_sha,
        "checked_new_modules": checked,
        "orphan_modules": orphan_modules,
        "hollow_kwargs": hollow_kwargs,
    }


__all__ = [
    "_WIRING_ENTRYPOINT_GLOBS",
    "_hollow_call_kwargs",
    "inspect_python_wiring_in_git",
]
