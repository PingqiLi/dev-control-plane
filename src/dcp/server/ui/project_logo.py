"""Project-agnostic favicon/logo discovery and safe serving helper for managed repositories."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

MAX_LOGO_BYTES = 256 * 1024
_GIT_TIMEOUT_SEC = 3.0
_MAX_CACHE_ENTRIES = 64
_MAX_DIR_DEPTH = 5

_LOGO_MIME_BY_EXT: dict[str, str] = {
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".webp": "image/webp",
}

_IGNORED_DIR_SEGMENTS: frozenset[str] = frozenset({
    ".git",
    "node_modules",
    "vendor",
    "dist",
    "build",
    "target",
    "out",
    ".next",
    ".nuxt",
    ".svelte-kit",
    ".venv",
    "venv",
    "__pycache__",
    "tests",
    "test",
    "__tests__",
    "spec",
    "fixtures",
    "testdata",
    "examples",
    "example",
    "storybook",
    "coverage",
    "tmp",
    "temp",
    "archive",
    "legacy",
    "migrations",
    "generated",
})

_TIER0_DIRS: frozenset[tuple[str, ...]] = frozenset({
    (),
    ("public",),
    ("static",),
    ("app",),
    ("assets",),
    ("assets", "brand"),
    ("assets", "icons"),
    ("assets", "img"),
    ("assets", "images"),
    ("src", "app"),
    ("src", "public"),
    ("src", "static"),
    ("src", "assets"),
})

_WEB_APP_ROOTS: frozenset[str] = frozenset({
    "apps",
    "packages",
    "services",
    "web",
    "frontend",
    "client",
    "ui",
    "www",
    "site",
    "portal",
    "dashboard",
    "desktop",
    "app",
})

_STANDARD_ASSET_DIRS: frozenset[str] = frozenset({
    "public",
    "static",
    "assets",
    "app",
    "icons",
    "brand",
})

_TIER1_SINGLE_DIRS: frozenset[str] = frozenset({
    "web",
    "frontend",
    "client",
    "ui",
    "www",
    "site",
    "portal",
    "dashboard",
    "desktop",
    "resources",
    "icons",
    "img",
    "images",
    "brand",
    ".github",
})

_FAVICON_SIZED_PNG_RE = re.compile(r"^favicon-(?:32|48|64|96|128|180|192|256|512)(?:x\d+)?\.png$")
_BRAND_SVG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,40}-(?:icon|logo|mark)\.svg$")
_BRAND_PNG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,40}-(?:icon|logo|mark)(?:-(?:64|96|128|180|192|256|512))?\.png$")

_SVG_FORBIDDEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"<\s*script\b", re.IGNORECASE),
    re.compile(r"<\s*foreignobject\b", re.IGNORECASE),
    re.compile(r"<\s*(?:iframe|object|embed)\b", re.IGNORECASE),
    re.compile(r"\bon[a-z]+\s*=", re.IGNORECASE),
    re.compile(r"(?:javascript|vbscript)\s*:", re.IGNORECASE),
    re.compile(r"data\s*:\s*text/html", re.IGNORECASE),
    re.compile(r"@import\b", re.IGNORECASE),
    re.compile(r"url\s*\(\s*['\"]?\s*https?://", re.IGNORECASE),
    re.compile(r"href\s*=\s*['\"]\s*https?://", re.IGNORECASE),
)

_EXACT_NAME_RANKS: dict[str, int] = {
    "favicon.svg": 0,
    "favicon.png": 1,
    "favicon.ico": 2,
    "favicon.webp": 3,
    "apple-touch-icon.png": 5,
    "apple-icon.svg": 5,
    "apple-icon.png": 5,
    "icon.svg": 6,
    "app-icon.svg": 6,
    "icon.png": 7,
    "app-icon.png": 7,
    "icon-128.png": 7,
    "icon-192.png": 7,
    "icon-256.png": 7,
    "icon-512.png": 7,
    "icon.ico": 8,
    "app-icon.ico": 8,
}

_BRAND_EXACT_RANKS: dict[str, int] = {
    "logo.svg": 9,
    "brand.svg": 9,
    "mark.svg": 9,
    "logo.png": 10,
    "logo.webp": 10,
    "brand.png": 10,
    "mark.png": 10,
}


@dataclass(frozen=True)
class ProjectLogo:
    """Validated project logo asset loaded from a managed project's repository."""

    rel_path: str
    content_type: str
    data: bytes
    sha256_short: str


_CACHE_LOCK = threading.Lock()
_STAT_TO_COMMIT_CACHE: OrderedDict[tuple[str, str], tuple[tuple[tuple[str, int, int, int], ...], str | None]] = OrderedDict()
_LOGO_CACHE: OrderedDict[tuple[str, str, str], ProjectLogo | None] = OrderedDict()


def clear_project_logo_cache() -> None:
    """Clear in-memory project logo caches (primarily for tests)."""
    with _CACHE_LOCK:
        _STAT_TO_COMMIT_CACHE.clear()
        _LOGO_CACHE.clear()


def project_logo_url(project_id: str, logo: ProjectLogo) -> str:
    """Build the same-origin cache-busted URL for a managed project's logo."""
    return f"/ui/assets/projects/{quote(project_id, safe='')}/logo?v={logo.sha256_short}"


def _lru_put(cache: OrderedDict[Any, Any], key: Any, value: Any) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > _MAX_CACHE_ENTRIES:
        cache.popitem(last=False)


def _normalize_repo_relpath(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned or cleaned.startswith("/") or "\x00" in cleaned:
        return None
    parts = [p for p in cleaned.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        return None
    ext = Path(parts[-1]).suffix.lower()
    if ext not in _LOGO_MIME_BY_EXT:
        return None
    return "/".join(parts)


def _extract_project_repo_info(project: dict[str, Any]) -> tuple[Path | None, str, str | None]:
    spec = project.get("spec") if isinstance(project.get("spec"), dict) else {}
    cfg = project.get("config") if isinstance(project.get("config"), dict) else {}
    if not cfg and isinstance(spec.get("config"), dict):
        cfg = spec["config"]

    default_branch = str(project.get("default_branch") or spec.get("default_branch") or "main").strip() or "main"

    ui_cfg = cfg.get("ui") if isinstance(cfg.get("ui"), dict) else {}
    explicit_logo = _normalize_repo_relpath(ui_cfg.get("logo_path") or cfg.get("logo_path"))

    verify_cfg = cfg.get("verify") if isinstance(cfg.get("verify"), dict) else {}
    merge_cfg = cfg.get("merge") if isinstance(cfg.get("merge"), dict) else {}
    cat_cfg = cfg.get("goal_catalog") if isinstance(cfg.get("goal_catalog"), dict) else {}
    candidates = (
        verify_cfg.get("repo_path"),
        merge_cfg.get("repo_path"),
        cat_cfg.get("repo_path"),
        cfg.get("bare_repo"),
        cfg.get("repo_path"),
        spec.get("bare_repo"),
        project.get("bare_repo"),
    )
    for raw in candidates:
        if isinstance(raw, (str, Path)) and str(raw).strip():
            repo_path = Path(str(raw).strip())
            if repo_path.is_dir():
                return repo_path, default_branch, explicit_logo
    return None, default_branch, explicit_logo


def _classify_logo_dir(dir_parts: tuple[str, ...]) -> int | None:
    if len(dir_parts) > _MAX_DIR_DEPTH:
        return None
    for seg in dir_parts:
        if seg in _IGNORED_DIR_SEGMENTS:
            return None
        if seg.startswith(".") and seg != ".github":
            return None
    if dir_parts in _TIER0_DIRS:
        return 0
    if len(dir_parts) == 1 and dir_parts[0] in _TIER1_SINGLE_DIRS:
        return 1
    if len(dir_parts) >= 2 and dir_parts[0] in _WEB_APP_ROOTS and dir_parts[-1] in _STANDARD_ASSET_DIRS:
        return 1
    if len(dir_parts) >= 2 and dir_parts[0] == "src" and dir_parts[-1] in _STANDARD_ASSET_DIRS:
        return 1
    if len(dir_parts) >= 2 and dir_parts[-2:] == ("src-tauri", "icons"):
        return 1
    if len(dir_parts) >= 1 and dir_parts[-1] in _STANDARD_ASSET_DIRS:
        return 2
    return None


def score_logo_candidate(rel_path: str) -> tuple[int, int, int, str] | None:
    """Return deterministic priority tuple `(name_rank, dir_tier, depth, rel_path)` or None."""
    norm = rel_path.strip().replace("\\", "/").lstrip("/")
    if not norm or "\x00" in norm:
        return None
    parts = norm.split("/")
    name = parts[-1].lower()
    ext = Path(name).suffix.lower()
    if ext not in _LOGO_MIME_BY_EXT:
        return None
    dir_parts = tuple(p.lower() for p in parts[:-1])
    dir_tier = _classify_logo_dir(dir_parts)
    if dir_tier is None:
        return None

    name_rank = _EXACT_NAME_RANKS.get(name)
    if name_rank is None and _FAVICON_SIZED_PNG_RE.match(name):
        name_rank = 4
    if name_rank is None:
        brand_rank = _BRAND_EXACT_RANKS.get(name)
        if brand_rank is not None and (dir_tier <= 1 or (dir_parts and dir_parts[-1] == "brand")):
            name_rank = brand_rank
    if name_rank is None and (not dir_parts or "brand" in dir_parts):
        if _BRAND_SVG_RE.match(name):
            name_rank = 11
        elif _BRAND_PNG_RE.match(name):
            name_rank = 12
    if name_rank is None:
        return None
    return (name_rank, dir_tier, len(dir_parts), norm)


def is_valid_logo_bytes(rel_path: str, data: bytes) -> bool:
    """Validate byte size, image magic header, and SVG safety constraints."""
    if not data or len(data) > MAX_LOGO_BYTES:
        return False
    ext = Path(rel_path).suffix.lower()
    if ext == ".png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if ext == ".ico":
        return data.startswith(b"\x00\x00\x01\x00") or data.startswith(b"\x89PNG\r\n\x1a\n")
    if ext == ".webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if ext == ".svg":
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return False
        lowered = text.lower()
        if "<svg" not in lowered or "</svg>" not in lowered:
            return False
        return not any(pat.search(text) for pat in _SVG_FORBIDDEN_PATTERNS)
    return False


def _build_project_logo(rel_path: str, data: bytes) -> ProjectLogo | None:
    ext = Path(rel_path).suffix.lower()
    mime = _LOGO_MIME_BY_EXT.get(ext)
    if not mime or not is_valid_logo_bytes(rel_path, data):
        return None
    digest = hashlib.sha256(data).hexdigest()[:12]
    return ProjectLogo(rel_path=rel_path, content_type=mime, data=data, sha256_short=digest)


def _locate_git_dir(repo_path: Path) -> Path | None:
    dot_git = repo_path / ".git"
    if dot_git.is_dir():
        return dot_git
    if (repo_path / "HEAD").is_file() and (repo_path / "objects").is_dir():
        return repo_path
    if dot_git.is_file():
        try:
            line = dot_git.read_text(encoding="utf-8", errors="ignore").strip()
            if line.lower().startswith("gitdir:"):
                raw_dir = line.split(":", 1)[1].strip()
                resolved = (repo_path / raw_dir).resolve()
                if resolved.is_dir():
                    return resolved
        except OSError:
            return None
    return None


def _git_ref_stat_fingerprint(git_dir: Path, branch: str) -> tuple[tuple[str, int, int, int], ...]:
    common_dir = git_dir
    commondir_file = git_dir / "commondir"
    if commondir_file.is_file():
        try:
            raw_common = commondir_file.read_text(encoding="utf-8", errors="ignore").strip()
            if raw_common:
                resolved_common = (git_dir / raw_common).resolve()
                if resolved_common.is_dir():
                    common_dir = resolved_common
        except OSError:
            pass
    branch_parts = [p for p in branch.strip("/").split("/") if p and p not in (".", "..")]
    probe_paths = [git_dir / "HEAD", common_dir / "packed-refs"]
    if branch_parts:
        probe_paths.append(common_dir.joinpath("refs", "heads", *branch_parts))
    fp: list[tuple[str, int, int, int]] = []
    for p in probe_paths:
        try:
            st = p.stat()
            fp.append((p.name, st.st_ino, st.st_mtime_ns, st.st_size))
        except OSError:
            fp.append((p.name, -1, -1, -1))
    return tuple(fp)


def _run_git(repo_path: Path, *args: str) -> bytes | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_GIT_TIMEOUT_SEC,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def _resolve_git_commit(repo_path: Path, git_dir: Path, branch: str) -> str | None:
    stat_fp = _git_ref_stat_fingerprint(git_dir, branch)
    stat_key = (str(repo_path), branch)
    with _CACHE_LOCK:
        cached = _STAT_TO_COMMIT_CACHE.get(stat_key)
        if cached is not None and cached[0] == stat_fp:
            _STAT_TO_COMMIT_CACHE.move_to_end(stat_key)
            return cached[1]

    commit_sha: str | None = None
    for ref in (f"refs/heads/{branch}", branch, "HEAD"):
        out = _run_git(repo_path, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        if out:
            cand = out.decode("utf-8", errors="ignore").strip()
            if cand:
                commit_sha = cand
                break

    with _CACHE_LOCK:
        _lru_put(_STAT_TO_COMMIT_CACHE, stat_key, (stat_fp, commit_sha))
    return commit_sha


def _resolve_logo_from_git(repo_path: Path, commit_sha: str, explicit_logo: str | None) -> ProjectLogo | None:
    if explicit_logo:
        raw = _run_git(repo_path, "show", f"{commit_sha}:{explicit_logo}")
        if raw is not None:
            logo = _build_project_logo(explicit_logo, raw)
            if logo is not None:
                return logo

    tree_raw = _run_git(repo_path, "ls-tree", "-r", "--name-only", "-z", commit_sha)
    if not tree_raw:
        return None
    scored: list[tuple[tuple[int, int, int, str], str]] = []
    for entry in tree_raw.split(b"\x00"):
        if not entry:
            continue
        rel = entry.decode("utf-8", errors="surrogateescape")
        score = score_logo_candidate(rel)
        if score is not None:
            scored.append((score, score[3]))
    scored.sort(key=lambda item: item[0])

    for _, rel_path in scored:
        raw = _run_git(repo_path, "show", f"{commit_sha}:{rel_path}")
        if raw is None:
            continue
        logo = _build_project_logo(rel_path, raw)
        if logo is not None:
            return logo
    return None


def _resolve_logo_from_plain_dir(repo_path: Path, explicit_logo: str | None) -> ProjectLogo | None:
    resolved_root = repo_path.resolve()

    def _safe_read(rel_path: str) -> bytes | None:
        try:
            target = (resolved_root / rel_path).resolve()
            if not target.is_relative_to(resolved_root) or not target.is_file():
                return None
            if target.stat().st_size > MAX_LOGO_BYTES:
                return None
            return target.read_bytes()
        except OSError:
            return None

    if explicit_logo:
        raw = _safe_read(explicit_logo)
        if raw is not None:
            logo = _build_project_logo(explicit_logo, raw)
            if logo is not None:
                return logo

    scored: list[tuple[tuple[int, int, int, str], str]] = []
    for cur_root, dirs, files in os.walk(resolved_root):
        rel_dir = Path(cur_root).relative_to(resolved_root)
        depth = 0 if str(rel_dir) == "." else len(rel_dir.parts)
        if depth >= _MAX_DIR_DEPTH:
            dirs[:] = []
        else:
            dirs[:] = [
                d
                for d in dirs
                if d.lower() not in _IGNORED_DIR_SEGMENTS and (not d.startswith(".") or d == ".github")
            ]
        for fname in files:
            rel_path = fname if depth == 0 else f"{rel_dir.as_posix()}/{fname}"
            score = score_logo_candidate(rel_path)
            if score is not None:
                scored.append((score, score[3]))
    scored.sort(key=lambda item: item[0])

    for _, rel_path in scored:
        raw = _safe_read(rel_path)
        if raw is None:
            continue
        logo = _build_project_logo(rel_path, raw)
        if logo is not None:
            return logo
    return None


def resolve_project_logo(project: dict[str, Any] | None) -> ProjectLogo | None:
    """Resolve and validate the best standard favicon/logo for a managed project."""
    if not isinstance(project, dict):
        return None
    repo_path, branch, explicit_logo = _extract_project_repo_info(project)
    if repo_path is None:
        return None

    git_dir = _locate_git_dir(repo_path)
    if git_dir is None:
        return _resolve_logo_from_plain_dir(repo_path, explicit_logo)

    commit_sha = _resolve_git_commit(repo_path, git_dir, branch)
    if not commit_sha:
        return None

    cache_key = (str(repo_path), commit_sha, explicit_logo or "")
    with _CACHE_LOCK:
        if cache_key in _LOGO_CACHE:
            _LOGO_CACHE.move_to_end(cache_key)
            return _LOGO_CACHE[cache_key]

    logo = _resolve_logo_from_git(repo_path, commit_sha, explicit_logo)
    with _CACHE_LOCK:
        _lru_put(_LOGO_CACHE, cache_key, logo)
    return logo


__all__ = [
    "MAX_LOGO_BYTES",
    "ProjectLogo",
    "clear_project_logo_cache",
    "is_valid_logo_bytes",
    "project_logo_url",
    "resolve_project_logo",
    "score_logo_candidate",
]
