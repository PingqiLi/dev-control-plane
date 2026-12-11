"""Shared canonical JSON, SHA-256 hashing, and strict input validation primitives.

Single source of truth for schema and security validation across DCP.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import tomllib
from pathlib import Path
from typing import Any

from .errors import ValidationError

_SLUG_RE = re.compile(r"^[a-z0-9]+(?:[._-][a-z0-9]+)*\Z")
_ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")
_GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}\Z")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
_REPO_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+\Z")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]+\Z")
_DOCKER_IMAGE_RE = re.compile(r"^[a-z0-9][a-z0-9._/:@-]{0,254}\Z")


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValidationError(message)


def canonical_bytes(value: Any) -> bytes:
    try:
        return json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode("ascii")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise ValidationError(f"value is not canonical JSON: {exc}") from exc


def canonical_text(value: Any) -> str:
    return canonical_bytes(value).decode("ascii")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_json(value: Any) -> str:
    return sha256_bytes(canonical_bytes(value))


def _unique_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValidationError(f"duplicate JSON key: {k}")
        out[k] = v
    return out


def _reject_constant(token: str) -> None:
    raise ValidationError(f"non-finite JSON number: {token}")


DEFAULT_JSON_MAX_BYTES = 256 * 1024


def loads_strict_json(raw: bytes | str, *, max_bytes: int = DEFAULT_JSON_MAX_BYTES) -> Any:
    data = raw.encode("utf-8") if isinstance(raw, str) else raw
    require(isinstance(data, (bytes, bytearray)), "JSON input must be bytes or str")
    require(len(data) <= max_bytes, f"JSON input exceeds {max_bytes} bytes")
    try:
        return json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_unique_object_pairs,
            parse_constant=_reject_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationError(f"malformed JSON: {exc}") from exc


def load_config_file(path: Path, *, max_bytes: int = 256 * 1024) -> dict[str, Any]:
    require(path.is_file(), f"config file not found: {path}")
    raw = path.read_bytes()
    require(len(raw) <= max_bytes, f"config file exceeds {max_bytes} bytes")
    if path.suffix.lower() == ".toml":
        try:
            obj = tomllib.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise ValidationError(f"malformed TOML config {path}: {exc}") from exc
    else:
        obj = loads_strict_json(raw, max_bytes=max_bytes)
    require(isinstance(obj, dict), "config root must be an object/table")
    return obj


def check_text(
    value: Any,
    label: str,
    *,
    min_len: int = 1,
    max_len: int = 256,
    allow_whitespace: bool = True,
) -> str:
    require(type(value) is str, f"{label} must be a string")
    require(min_len <= len(value) <= max_len, f"{label} length out of range")
    require(value == value.strip(), f"{label} must not have leading/trailing whitespace")
    for ch in value:
        code = ord(ch)
        if code < 32 or code == 127:
            raise ValidationError(f"{label} contains control characters")
        if not allow_whitespace and ch.isspace():
            raise ValidationError(f"{label} must not contain whitespace")
    return value


def check_slug(value: Any, label: str, *, max_len: int = 64) -> str:
    text = check_text(value, label, min_len=1, max_len=max_len, allow_whitespace=False)
    require(_SLUG_RE.fullmatch(text) is not None, f"{label} must be a lowercase slug")
    return text


def check_env_name(value: Any, label: str) -> str:
    text = check_text(value, label, min_len=1, max_len=128, allow_whitespace=False)
    require(_ENV_RE.fullmatch(text) is not None, f"{label} must be a valid env var name")
    return text


def check_git_sha(value: Any, label: str) -> str:
    require(
        type(value) is str and _GIT_SHA_RE.fullmatch(value) is not None,
        f"{label} must be a 40-char lowercase git sha",
    )
    return value


def check_sha256(value: Any, label: str) -> str:
    require(
        type(value) is str and _SHA256_RE.fullmatch(value) is not None,
        f"{label} must be a 64-char lowercase sha256 digest",
    )
    return value


def check_repo_slug(value: Any, label: str) -> str:
    """Validate 'owner/repo' rejecting '.', '..', and path-traversal sequences."""
    require(type(value) is str and 3 <= len(value) <= 200, f"{label} must be 'owner/repo'")
    parts = value.split("/")
    require(len(parts) == 2, f"{label} must have exactly one '/'")
    for seg in parts:
        require(
            bool(seg)
            and seg not in (".", "..")
            and ".." not in seg
            and not seg.startswith("-")
            and _REPO_SEGMENT_RE.fullmatch(seg) is not None,
            f"{label} contains unsafe segment '{seg}'",
        )
    return value


def check_branch_name(value: Any, label: str = "branch") -> str:
    text = check_text(value, label, min_len=1, max_len=128, allow_whitespace=False)
    require(
        _BRANCH_RE.fullmatch(text) is not None
        and not text.startswith(("/", "-", "."))
        and not text.endswith(("/", ".", ".lock"))
        and ".." not in text
        and "//" not in text
        and "@{" not in text,
        f"{label} is not a safe git branch name: {text}",
    )
    return text


def check_docker_image(value: Any, label: str = "docker_image") -> str:
    text = check_text(value, label, min_len=1, max_len=255, allow_whitespace=False)
    require(
        not text.startswith("-") and _DOCKER_IMAGE_RE.fullmatch(text) is not None,
        f"{label} is not a valid docker image reference",
    )
    return text


def check_safe_relpath(value: Any, label: str = "path") -> str:
    """Validate a relative path with no leading '/', '..', or option-like '-'."""
    text = check_text(value, label, min_len=1, max_len=512)
    if text == ".":
        return "."
    p = Path(text)
    require(
        not p.is_absolute()
        and not text.startswith("-")
        and ".." not in p.parts
        and "\x00" not in text,
        f"{label} must be a safe relative path without '..': {text}",
    )
    return p.as_posix()


def check_positive_int(value: Any, label: str, *, maximum: int | None = None) -> int:
    require(type(value) is int and value > 0, f"{label} must be a positive integer")
    if maximum is not None:
        require(value <= maximum, f"{label} exceeds maximum {maximum}")
    return value


def check_finite_number(value: Any, label: str) -> float:
    require(type(value) in (int, float) and math.isfinite(value), f"{label} must be finite")
    return float(value)


def check_exact_keys(
    value: Any,
    required: set[str],
    label: str,
    *,
    optional: set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    require(type(value) is dict, f"{label} must be a JSON object")
    keys = set(value.keys())
    allowed = required | (optional or set())
    missing = required - keys
    extra = keys - allowed
    if missing:
        raise ValidationError(f"{label} missing required fields: {sorted(missing)}")
    if extra:
        raise ValidationError(f"{label} has unexpected fields: {sorted(extra)}")
    return value
