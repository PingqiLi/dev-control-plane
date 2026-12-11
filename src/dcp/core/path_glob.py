"""Component-aware matching of repository-relative paths."""

from fnmatch import fnmatchcase
from functools import cache
from pathlib import PurePosixPath


def _matches(path: str, pattern: str) -> bool:
    if not path or not pattern:
        return False
    parts = PurePosixPath(path).parts
    segments = PurePosixPath(pattern).parts
    if not parts or not segments:
        return False
    if not any(char in pattern for char in "*?["):
        return parts[:len(segments)] == segments

    @cache
    def match(i: int, j: int) -> bool:
        if j == len(segments):
            return i == len(parts)
        if segments[j] == "**":
            return any(match(k, j + 1) for k in range(i, len(parts) + 1))
        return i < len(parts) and fnmatchcase(parts[i], segments[j]) and match(i + 1, j + 1)

    return match(0, 0)


def matches_globs(path: str, patterns) -> bool:
    """An exclusion wins for that file. An exclusion-only list includes other paths."""
    if not path:
        return False
    includes = [p for p in patterns if not p.startswith("!")]
    excludes = [p[1:] for p in patterns if p.startswith("!")]
    return bool(patterns) and (not includes or any(_matches(path, p) for p in includes)) and not any(
        _matches(path, p) for p in excludes
    )
