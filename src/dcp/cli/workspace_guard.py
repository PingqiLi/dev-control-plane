"""Project-agnostic workspace mirror sync, cross-host SessionStart guard, hooks, doctor & worktree lifecycle.

Design invariants:
- Pure Python standard library only (zero heavy `dcp.server`/`dcp.core` imports) so
  `dcp hook session-start` cold-starts in ~20-60 ms (< 100 ms budget).
- Layer 1 mirror sync NEVER executes `reset`, `stash`, `clean`, or `checkout`. It only
  fast-forwards (`--ff-only`) when HEAD is on `main_branch`, the working tree is 100%
  clean, and HEAD is a strict ancestor of `<canonical_remote>/<main_branch>`.
- Layer 2 SessionStart hook performs zero network I/O, stays silent (`{}`) for non-DCP
  or fresh workspaces, and fails open (`{}` + exit 0) on any unexpected error.
- Codex CLI hook installer preserves existing array index positions in `~/.codex/hooks.json`
  and NEVER modifies or fabricates `trusted_hash` entries in `~/.codex/config.toml`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from .remote_matching import _normalize_repo_url, match_urls
from .hints import ack_command, task_command
from .contract_snapshot import snapshot as interface_snapshot
from .guard_session import (
    build_session_start_message as _build_session_start_message,
    collect_doctor_guard_warnings,
    evaluate_guard_watch_message,
    evaluate_mirror_dirty_stall,
    guard_content_fingerprint,
    record_mirror_sync_status,
    record_session_guard_injection,
    resolve_guard_event_name,
)


DEFAULT_CANONICAL_REMOTE = "canonical-local"
DEFAULT_MAIN_BRANCH = "main"
DEFAULT_GUARD_FILES: tuple[str, ...] = ("AGENTS.md",)
DEFAULT_BEHIND_WARN_COMMITS = 20
DEFAULT_DAEMON_INTERVAL_SECONDS = 180
MAX_LOG_BYTES = 262_144
MACOS_LAUNCHD_LABEL = "local.dcp.mirror-sync"
SYSTEMD_SERVICE_NAME = "dcp-mirror-sync.service"
SYSTEMD_TIMER_NAME = "dcp-mirror-sync.timer"
SUPPORTED_HOOK_HOSTS = ("antigravity", "codex", "claude-code")

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_GIT_SUBPROC_BASE_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


def _subproc_env() -> dict[str, str]:
    env = os.environ.copy()
    cur_path = env.get("PATH", "")
    env["PATH"] = f"{_GIT_SUBPROC_BASE_PATH}:{cur_path}" if cur_path else _GIT_SUBPROC_BASE_PATH
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git_bytes(repo: Path, *args: str, timeout: int = 10) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        timeout=timeout,
        env=_subproc_env(),
        check=False,
    )


def _git_text(repo: Path, *args: str, timeout: float = 15) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=_subproc_env(),
        check=False,
    )


def _utc_now_iso() -> str:
    import datetime

    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_filename(raw: str) -> str:
    cleaned = _SAFE_NAME_RE.sub("_", str(raw or "").strip()).strip("._-")
    return cleaned or "default"


# ---------------------------------------------------------------------------
# Paths, registry & .dcp.toml [workspace_guard] parsing
# ---------------------------------------------------------------------------


def mirrors_registry_path(explicit: Path | None = None) -> Path:
    if explicit is not None:
        return explicit.expanduser()
    env_mirrors = os.environ.get("DCP_MIRRORS_FILE", "").strip()
    if env_mirrors:
        return Path(env_mirrors).expanduser()
    env_cfg = os.environ.get("DCP_CONFIG", "").strip()
    if env_cfg:
        return Path(env_cfg).expanduser().parent / "local_mirrors.json"
    return Path.home() / ".config" / "dcp" / "local_mirrors.json"


def guard_state_dir() -> Path:
    env_state = os.environ.get("DCP_STATE_DIR", "").strip()
    if env_state:
        return Path(env_state).expanduser() / "workspace-guard"
    return Path.home() / ".local" / "state" / "dcp" / "workspace-guard"


def _append_guard_log(msg: str) -> None:
    state_dir = guard_state_dir()
    log_file = state_dir / "mirror-sync.log"
    line = f"[{_utc_now_iso()}] {msg}\n"
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        if log_file.exists() and log_file.stat().st_size > MAX_LOG_BYTES:
            data = log_file.read_bytes()[-MAX_LOG_BYTES // 2 :]
            log_file.write_bytes(data)
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


def atomic_write_json(path: Path, data: Any) -> None:
    """Replace a JSON file atomically in its parent directory."""
    import tempfile

    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, indent=2, ensure_ascii=False, sort_keys=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _normalize_guard_files(raw: Any) -> list[str]:
    if raw is None:
        return list(DEFAULT_GUARD_FILES)
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return list(DEFAULT_GUARD_FILES)
    out: list[str] = []
    for item in raw:
        s = str(item or "").strip().lstrip("/")
        if s and s not in out:
            out.append(s)
    return out or list(DEFAULT_GUARD_FILES)


def read_local_dcp_file(repo_root: Path) -> dict[str, Any]:
    for fname in (".dcp.toml", ".dcp.json"):
        cand = repo_root / fname
        if not cand.is_file():
            continue
        try:
            if fname.endswith(".toml"):
                data = tomllib.loads(cand.read_text(encoding="utf-8"))
            else:
                data = json.loads(cand.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            return {}
    return {}


def parse_workspace_guard_config(
    raw_doc: dict[str, Any] | None,
    *,
    default_branch: str | None = None,
    default_remote: str | None = None,
) -> dict[str, Any]:
    doc = raw_doc if isinstance(raw_doc, dict) else {}
    wg = doc.get("workspace_guard") if isinstance(doc.get("workspace_guard"), dict) else {}

    branch_fallback = (
        str(doc.get("default_branch") or "").strip()
        or str(default_branch or "").strip()
        or DEFAULT_MAIN_BRANCH
    )
    remote_fallback = str(doc.get("land_remote") or default_remote or "").strip() or DEFAULT_CANONICAL_REMOTE

    canonical_remote = str(wg.get("canonical_remote") or "").strip() or remote_fallback
    main_branch = str(wg.get("main_branch") or "").strip() or branch_fallback
    guard_files = _normalize_guard_files(wg.get("guard_files"))

    raw_behind = wg.get("behind_warn_commits", DEFAULT_BEHIND_WARN_COMMITS)
    try:
        behind_warn_commits = max(1, int(raw_behind))
    except (TypeError, ValueError):
        behind_warn_commits = DEFAULT_BEHIND_WARN_COMMITS

    raw_auto = wg.get("auto_ff_mirror", True)
    auto_ff_mirror = bool(raw_auto) if isinstance(raw_auto, bool) else True

    return {
        "canonical_remote": canonical_remote,
        "main_branch": main_branch,
        "guard_files": guard_files,
        "behind_warn_commits": behind_warn_commits,
        "auto_ff_mirror": auto_ff_mirror,
    }


def extract_git_remotes(repo_path: Path) -> dict[str, str]:
    """Return mapping of remote_name -> fetch URL for a git repo."""
    if not repo_path.exists():
        return {}
    try:
        proc = _git_text(repo_path, "remote", "-v", timeout=5)
    except (OSError, subprocess.SubprocessError):
        return {}
    if proc.returncode != 0:
        return {}
    remotes: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        name, sep, value = line.partition("\t")
        url, _, kind = value.rpartition(" ")
        if sep and kind == "(fetch)":
            remotes[name] = url
    return remotes


def resolve_canonical_remote(repo_path: Path, *, raw_doc: dict[str, Any] | None = None,
                             repo_path_hint: str | None = None) -> str:
    doc = read_local_dcp_file(repo_path) if raw_doc is None else raw_doc
    guard = doc.get("workspace_guard")
    explicit = guard.get("canonical_remote") if isinstance(guard, dict) else None
    if configured := str(explicit or doc.get("land_remote") or "").strip():
        return configured
    for key in ("dcp.landRemote", "dcp.canonicalRemote"):
        try:
            result = _git_text(repo_path, "config", "--show-scope", "--get", key, timeout=5)
        except (OSError, subprocess.SubprocessError):
            break
        scope, _, value = result.stdout.partition("\t")
        if scope in ("local", "worktree") and value.strip():
            return value.strip()
    remotes = extract_git_remotes(repo_path)
    if not remotes:
        return DEFAULT_CANONICAL_REMOTE
    if repo_path_hint:
        urls = {name: [url] for name, url in remotes.items()}
        if matched := match_urls(urls, [repo_path_hint], f"canonical remote for {repo_path_hint} (set canonical_remote)"):
            return matched
    for preferred in ("canonical-local", "dcp-local"):
        if preferred in remotes:
            return preferred
    for prefix in ("canonical", "dcp"):
        for name in sorted(remotes):
            if name.lower().startswith(prefix):
                return name
    if "origin" in remotes:
        return "origin"
    return sorted(remotes)[0]


def resolve_primary_repo_root(repo_path: Path) -> tuple[Path, bool]:
    """Return (primary_repo_root, is_linked_worktree) for a git checkout."""
    resolved = repo_path.resolve()
    dot_git = resolved / ".git"
    if dot_git.is_dir():
        return resolved, False
    if dot_git.is_file():
        primary = _primary_repo_from_git_file(dot_git)
        if primary is not None:
            return primary, True
        return resolved, True
    return resolved, False


def _primary_repo_from_git_file(dot_git_file: Path) -> Path | None:
    try:
        text = dot_git_file.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    for line in text.splitlines():
        s = line.strip()
        if s.lower().startswith("gitdir:"):
            raw_target = s.split(":", 1)[1].strip()
            if not raw_target:
                return None
            target = Path(raw_target)
            if not target.is_absolute():
                target = (dot_git_file.parent / target).resolve()
            parts = target.parts
            for idx in range(len(parts) - 2, -1, -1):
                if parts[idx] == ".git" and idx + 1 < len(parts) and parts[idx + 1] == "worktrees":
                    return Path(*parts[:idx])
            return None
    return None


def load_mirrors_registry(path: Path | None = None) -> dict[str, dict[str, Any]]:
    reg_path = mirrors_registry_path(path)
    if not reg_path.is_file():
        return {}
    try:
        data = json.loads(reg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    raw_projects = data.get("projects") if isinstance(data.get("projects"), dict) else {}
    out: dict[str, dict[str, Any]] = {}
    for pid, entry in raw_projects.items():
        if not isinstance(pid, str) or not pid.strip() or not isinstance(entry, dict):
            continue
        mirror_path = str(entry.get("mirror_repo_path") or "").strip()
        if not mirror_path:
            continue
        out[pid.strip()] = {
            "project_id": pid.strip(),
            "mirror_repo_path": mirror_path,
            **({"worktree": entry["worktree"]} if "worktree" in entry else {}),
            "canonical_remote": str(entry.get("canonical_remote") or DEFAULT_CANONICAL_REMOTE).strip()
            or DEFAULT_CANONICAL_REMOTE,
            "main_branch": str(entry.get("main_branch") or DEFAULT_MAIN_BRANCH).strip() or DEFAULT_MAIN_BRANCH,
            "guard_files": _normalize_guard_files(entry.get("guard_files")),
            "behind_warn_commits": max(1, int(entry.get("behind_warn_commits", DEFAULT_BEHIND_WARN_COMMITS))),
            "auto_ff_mirror": bool(entry.get("auto_ff_mirror", True)),
            "remote_urls": [
                str(u).strip()
                for u in (entry.get("remote_urls") or [])
                if isinstance(u, str) and str(u).strip()
            ],
            "updated_at": str(entry.get("updated_at") or ""),
        }
    return out


def save_mirrors_registry(projects: dict[str, dict[str, Any]], path: Path | None = None) -> Path:
    reg_path = mirrors_registry_path(path)
    payload = {
        "version": 1,
        "updated_at": _utc_now_iso(),
        "projects": {pid: projects[pid] for pid in sorted(projects)},
    }
    atomic_write_json(reg_path, payload)
    return reg_path


def register_local_mirror(
    project_id: str,
    repo_path: Path,
    *,
    canonical_remote: str | None = None,
    main_branch: str | None = None,
    guard_files: list[str] | None = None,
    behind_warn_commits: int | None = None,
    auto_ff_mirror: bool | None = None,
    repo_path_hint: str | None = None,
    allow_linked_worktree: bool = False,
    registry_path: Path | None = None,
) -> dict[str, Any]:
    pid = str(project_id or "").strip()
    if not pid:
        raise ValueError("project_id is required")

    resolved_input = repo_path.expanduser().resolve()
    primary_root, is_linked = resolve_primary_repo_root(resolved_input)
    target_root = resolved_input if (allow_linked_worktree and is_linked) else primary_root

    projects = load_mirrors_registry(registry_path)
    existing = projects.get(pid, {})

    # If invoked from a linked worktree and we already have a registered primary mirror, keep it.
    if is_linked and not allow_linked_worktree and existing.get("mirror_repo_path"):
        existing_path = Path(existing["mirror_repo_path"])
        if existing_path.exists():
            target_root = existing_path.resolve()

    local_doc = read_local_dcp_file(target_root)
    parsed_wg = parse_workspace_guard_config(
        local_doc,
        default_branch=main_branch or existing.get("main_branch"),
    )

    eff_remote = str(canonical_remote or "").strip() or resolve_canonical_remote(
        target_root, raw_doc=local_doc, repo_path_hint=repo_path_hint
    )
    eff_branch = str(main_branch or "").strip() or parsed_wg["main_branch"]
    eff_guard_files = (
        _normalize_guard_files(guard_files) if guard_files is not None else parsed_wg["guard_files"]
    )
    eff_behind = (
        max(1, int(behind_warn_commits))
        if behind_warn_commits is not None
        else parsed_wg["behind_warn_commits"]
    )
    eff_auto_ff = bool(auto_ff_mirror) if auto_ff_mirror is not None else parsed_wg["auto_ff_mirror"]

    remotes = extract_git_remotes(target_root)
    remote_urls = sorted({_normalize_repo_url(u) for u in remotes.values() if _normalize_repo_url(u)})

    entry: dict[str, Any] = {
        "project_id": pid,
        "mirror_repo_path": str(target_root),
        **({"worktree": existing["worktree"]} if "worktree" in existing else {}),
        "canonical_remote": eff_remote,
        "main_branch": eff_branch,
        "guard_files": eff_guard_files,
        "behind_warn_commits": eff_behind,
        "auto_ff_mirror": eff_auto_ff,
        "remote_urls": remote_urls,
        "updated_at": _utc_now_iso(),
    }
    projects[pid] = entry
    reg_file = save_mirrors_registry(projects, registry_path)
    return {"registry_path": str(reg_file), "mirror": entry, "linked_worktree_resolved": is_linked}


def unregister_local_mirror(project_id: str, *, registry_path: Path | None = None) -> dict[str, Any]:
    pid = str(project_id or "").strip()
    projects = load_mirrors_registry(registry_path)
    existed = pid in projects
    projects.pop(pid, None)
    reg_file = save_mirrors_registry(projects, registry_path)
    return {"registry_path": str(reg_file), "project_id": pid, "removed": existed}


def format_workspace_guard_toml_section(cfg: dict[str, Any]) -> str:
    guard_files = _normalize_guard_files(cfg.get("guard_files"))
    lines = [
        "",
        "[workspace_guard]",
        f"main_branch = {json.dumps(str(cfg.get('main_branch') or DEFAULT_MAIN_BRANCH))}",
        f"guard_files = {json.dumps(guard_files)}",
        f"behind_warn_commits = {max(1, int(cfg.get('behind_warn_commits', DEFAULT_BEHIND_WARN_COMMITS)))}",
        f"auto_ff_mirror = {'true' if bool(cfg.get('auto_ff_mirror', True)) else 'false'}",
    ]
    if remote := cfg.get("canonical_remote"):
        lines.append(f"canonical_remote = {json.dumps(remote)}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Layer 1: Safe fast-forward mirror sync + single daemon + land trigger
# ---------------------------------------------------------------------------


def sync_mirror_entry(entry: dict[str, Any], *, force_enabled: bool = False) -> dict[str, Any]:
    import fcntl

    pid = str(entry.get("project_id") or "").strip() or "unknown"
    repo_dir = Path(str(entry.get("mirror_repo_path") or "")).expanduser()
    remote_name = str(entry.get("canonical_remote") or DEFAULT_CANONICAL_REMOTE).strip()
    main_branch = str(entry.get("main_branch") or DEFAULT_MAIN_BRANCH).strip()
    remote_ref = f"{remote_name}/{main_branch}"

    base_res: dict[str, Any] = {
        "project_id": pid,
        "mirror_repo_path": str(repo_dir),
        "remote_ref": remote_ref,
        "status": "unknown",
    }

    if not entry.get("auto_ff_mirror", True) and not force_enabled:
        base_res["status"] = "skipped_disabled"
        return base_res

    if not (repo_dir / ".git").exists():
        _append_guard_log(f"SKIP [{pid}]: repo missing at {repo_dir}")
        base_res["status"] = "skipped_missing"
        return base_res

    locks_dir = guard_state_dir() / "locks"
    locks_dir.mkdir(parents=True, exist_ok=True)
    lock_file = locks_dir / f"{_safe_filename(pid)}.lock"

    with lock_file.open("w", encoding="utf-8") as lock_fh:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            base_res["status"] = "skipped_locked"
            return base_res

        # 1. Fetch canonical remote branch without touching the working tree.
        try:
            fetch = _git_text(repo_dir, "fetch", "--quiet", remote_name, main_branch, timeout=30)
        except subprocess.TimeoutExpired:
            _append_guard_log(f"WARN [{pid}]: git fetch timed out ({remote_ref})")
            base_res["status"] = "fetch_timeout"
            return base_res
        if fetch.returncode != 0:
            err = (fetch.stderr or fetch.stdout).strip().splitlines()[:1]
            err_msg = err[0] if err else ""
            _append_guard_log(f"WARN [{pid}]: git fetch failed rc={fetch.returncode}: {err_msg}")
            record_mirror_sync_status(pid, "fetch_failed")
            base_res["status"] = "fetch_failed"
            base_res["detail"] = err_msg
            return base_res

        # 2. Lossless prune of dead worktree metadata whose directory no longer exists.
        try:
            _git_text(repo_dir, "worktree", "prune", "--expire=now", timeout=15)
        except (OSError, subprocess.SubprocessError):
            pass

        # 3. Require HEAD on main_branch (never detached or feature branch).
        branch_res = _git_text(repo_dir, "symbolic-ref", "--quiet", "--short", "HEAD", timeout=10)
        cur_branch = branch_res.stdout.strip()
        if branch_res.returncode != 0 or cur_branch != main_branch:
            _append_guard_log(
                f"SKIP [{pid}]: HEAD not on {main_branch} (branch={cur_branch or 'detached'})"
            )
            record_mirror_sync_status(pid, "skipped_branch")
            base_res["status"] = "skipped_branch"
            base_res["branch"] = cur_branch or "detached"
            return base_res

        head_res = _git_text(repo_dir, "rev-parse", "HEAD", timeout=10)
        target_res = _git_text(repo_dir, "rev-parse", remote_ref, timeout=10)
        if head_res.returncode != 0 or target_res.returncode != 0:
            _append_guard_log(f"WARN [{pid}]: unable to resolve HEAD or {remote_ref}")
            base_res["status"] = "ref_missing"
            return base_res

        head_sha = head_res.stdout.strip()
        target_sha = target_res.stdout.strip()
        base_res["before_sha"] = head_sha
        base_res["target_sha"] = target_sha
        if head_sha == target_sha:
            record_mirror_sync_status(pid, "up_to_date", head_sha=head_sha, target_sha=target_sha)
            base_res["status"] = "up_to_date"
            return base_res

        # 4. Require completely clean working tree (no modified, staged, or untracked files).
        status_res = _git_text(
            repo_dir, "status", "--porcelain", "--untracked-files=normal", timeout=15
        )
        if status_res.returncode != 0 or status_res.stdout.strip():
            _append_guard_log(
                f"SKIP [{pid}]: working tree dirty; keeping {head_sha[:9]} (remote {target_sha[:9]})"
            )
            record_mirror_sync_status(pid, "skipped_dirty", head_sha=head_sha, target_sha=target_sha)
            base_res["status"] = "skipped_dirty"
            return base_res

        # 5. Require HEAD to be a pure ancestor of target (zero local ahead/diverged commits).
        anc = _git_text(repo_dir, "merge-base", "--is-ancestor", head_sha, target_sha, timeout=10)
        if anc.returncode != 0:
            _append_guard_log(
                f"SKIP [{pid}]: HEAD {head_sha[:9]} diverged from {target_sha[:9]}"
            )
            record_mirror_sync_status(pid, "skipped_diverged", head_sha=head_sha, target_sha=target_sha)
            base_res["status"] = "skipped_diverged"
            return base_res

        # 6. Safe fast-forward only.
        ff = _git_text(repo_dir, "merge", "--ff-only", "--quiet", remote_ref, timeout=30)
        if ff.returncode != 0:
            err = (ff.stderr or ff.stdout).strip().splitlines()[:1]
            err_msg = err[0] if err else ""
            _append_guard_log(f"WARN [{pid}]: ff-only merge failed: {err_msg}")
            base_res["status"] = "ff_failed"
            base_res["detail"] = err_msg
            return base_res

        _append_guard_log(f"UPDATED [{pid}]: {main_branch} {head_sha[:9]} -> {target_sha[:9]}")
        record_mirror_sync_status(pid, "updated", head_sha=target_sha, target_sha=target_sha)
        base_res["status"] = "updated"
        base_res["after_sha"] = target_sha
        return base_res


def _wait_for_operation_terminal(
    project_id: str,
    operation_id: str,
    *,
    core_url: str,
    token: str | None = None,
    timeout_seconds: float = 300.0,
    poll_interval: float = 2.0,
) -> str | None:
    """Poll remote DCP Core until an operation reaches terminal state or timeout."""
    import time
    import urllib.error
    import urllib.request
    from urllib.parse import quote

    deadline = time.monotonic() + max(1.0, float(timeout_seconds))
    url = f"{core_url.rstrip('/')}/v1/projects/{quote(project_id, safe='')}/operations/{quote(operation_id, safe='')}"
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    consecutive_errors = 0
    while time.monotonic() < deadline:
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            op = data.get("operation") if isinstance(data, dict) and isinstance(data.get("operation"), dict) else data
            state = str(op.get("state") or "").strip().lower() if isinstance(op, dict) else ""
            if state in ("succeeded", "failed", "cancelled", "uncertain"):
                return state
            consecutive_errors = 0
        except (urllib.error.URLError, OSError, json.JSONDecodeError, ValueError):
            consecutive_errors += 1
            if consecutive_errors >= 3:
                return None
        time.sleep(max(0.2, float(poll_interval)))
    return None


def _unique_config_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate client config key")
    return data


def _reject_nonfinite_config_number(value: str) -> None:
    raise ValueError("non-finite client config number")


def read_client_origin_and_token(
    *,
    config_path: Path | None = None,
    core_url: str | None = None,
    token_env: str | None = None,
) -> tuple[str | None, str | None]:
    """Resolve the endpoint and credentials from explicit options or client configuration."""
    if core_url and config_path is None:
        return core_url.strip(), os.environ.get(token_env) if token_env else None
    config = _watch_config_path(config_path)
    if not config.is_file() or config.stat().st_size > 256 * 1024:
        return None, None
    try:
        raw = config.read_text(encoding="utf-8")
        if config.suffix.lower() == ".toml":
            cfg = tomllib.loads(raw)
        else:
            cfg = json.loads(raw, object_pairs_hook=_unique_config_keys, parse_constant=_reject_nonfinite_config_number)
        origin = cfg.get("core_url") or cfg.get("origin")
        if not isinstance(origin, str) or not origin.strip():
            return None, None
        key = cfg.get("token_env") or cfg.get("token_env_ref")
        token = os.environ.get(str(key)) if key else None
        if not token and cfg.get("token_file"):
            tf = Path(str(cfg["token_file"])).expanduser()
            if tf.is_file():
                token = tf.read_text(encoding="utf-8").strip() or None
        return origin.strip(), token
    except (OSError, ValueError, AttributeError):
        return None, None


def _watch_config_path(explicit: Path | None = None) -> Path:
    if explicit is not None:
        return explicit.expanduser()
    if os.environ.get("DCP_CONFIG"):
        return Path(os.environ["DCP_CONFIG"]).expanduser()
    return Path.home() / ".config/dcp/client.toml"


def sync_mirrors(
    *,
    project_id: str | None = None,
    sync_all: bool = False,
    registry_path: Path | None = None,
    wait_operation_id: str | None = None,
    wait_timeout: float = 300.0,
    config_path: Path | None = None,
    core_url: str | None = None,
    token_env: str | None = None,
    land_worktree: str | None = None,
    land_commit: str | None = None,
    auto_gc: bool | None = None,
) -> dict[str, Any]:
    projects = load_mirrors_registry(registry_path)
    landed_marked = False
    if project_id:
        entry = projects.get(project_id)
        if entry is None:
            return {
                "registry_path": str(mirrors_registry_path(registry_path)),
                "results": [
                    {
                        "project_id": project_id,
                        "status": "not_registered",
                    }
                ],
            }
        term_state: str | None = None
        if wait_operation_id:
            origin, token = read_client_origin_and_token(
                config_path=config_path, core_url=core_url, token_env=token_env
            )
            if origin:
                term_state = _wait_for_operation_terminal(
                    project_id,
                    wait_operation_id,
                    core_url=origin,
                    token=token,
                    timeout_seconds=wait_timeout,
                )
                if term_state in ("failed", "cancelled"):
                    return {
                        "registry_path": str(mirrors_registry_path(registry_path)),
                        "results": [
                            {
                                "project_id": project_id,
                                "status": f"skipped_op_{term_state}",
                                "operation_id": wait_operation_id,
                            }
                        ],
                    }
        if land_worktree and land_commit and (not wait_operation_id or term_state == "succeeded"):
            from .worktree_gc import mark_landed_worktree

            landed_marked = mark_landed_worktree(project_id, land_commit, cwd=Path(land_worktree)) is not None
        targets = [entry]
    else:
        targets = [projects[pid] for pid in sorted(projects)]

    results = [sync_mirror_entry(e, force_enabled=False) for e in targets]
    payload: dict[str, Any] = {
        "registry_path": str(mirrors_registry_path(registry_path)),
        "synced_all": bool(sync_all or not project_id),
        "results": results,
    }
    if landed_marked:
        payload["landed_worktree_marked"] = True
    if bool(sync_all) and auto_gc is not False:
        from .worktree_gc import maybe_auto_gc_worktrees

        payload["auto_worktree_gc"] = maybe_auto_gc_worktrees(registry_path=registry_path)
    return payload


def trigger_background_mirror_sync(
    project_id: str,
    *,
    operation_id: str | None = None,
    operation_state: str | None = None,
    config_path: Path | None = None,
    core_url: str | None = None,
    token_env: str | None = None,
    registry_path: Path | None = None,
    land_worktree: Path | str | None = None,
    land_commit: str | None = None,
) -> bool:
    """Spawn a detached non-blocking `dcp mirror sync --project <id> --quiet` after `dcp land`."""
    if os.environ.get("DCP_NO_AUTO_MIRROR_SYNC", "").strip().lower() in ("1", "true", "yes"):
        return False
    projects = load_mirrors_registry(registry_path)
    entry = projects.get(project_id)
    if not entry or not entry.get("auto_ff_mirror", True):
        return False

    cmd: list[str] = [sys.executable, "-m", "dcp"]
    if config_path is not None:
        cmd.extend(["--config", str(config_path)])
    if core_url:
        cmd.extend(["--core-url", str(core_url)])
    if token_env:
        cmd.extend(["--token-env", str(token_env)])
    cmd.extend(["mirror", "sync", "--project", project_id, "--quiet"])
    if operation_id and str(operation_state or "").strip().lower() in ("queued", "running"):
        cmd.extend(["--wait-op", str(operation_id)])
    eff_wt = Path(land_worktree).expanduser().resolve() if land_worktree else None
    if eff_wt is None and land_commit:
        from .worktree_gc import linked_worktree_root

        eff_wt = linked_worktree_root()
    if eff_wt is not None and land_commit:
        cmd.extend(["--land-worktree", str(eff_wt), "--land-commit", str(land_commit)])

    try:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            env=os.environ.copy(),
        )
        return True
    except OSError:
        return False


def resolve_dcp_command(dcp_bin: str | None = None) -> list[str]:
    import shutil

    if dcp_bin and str(dcp_bin).strip():
        return [str(dcp_bin).strip()]
    which = shutil.which("dcp")
    if which:
        return [which]
    venv_dcp = Path(sys.prefix) / "bin" / "dcp"
    if venv_dcp.is_file() and os.access(venv_dcp, os.X_OK):
        return [str(venv_dcp)]
    return [sys.executable, "-m", "dcp"]


def install_mirror_daemon(
    *,
    interval_seconds: int = DEFAULT_DAEMON_INTERVAL_SECONDS,
    dcp_bin: str | None = None,
    platform_override: str | None = None,
    launch_agents_dir: Path | None = None,
    systemd_user_dir: Path | None = None,
    dry_run: bool = False,
    load_service: bool = True,
) -> dict[str, Any]:
    import plistlib
    import shlex

    interval = max(30, int(interval_seconds))
    plat = platform_override or sys.platform
    dcp_argv = resolve_dcp_command(dcp_bin)
    sync_argv = [*dcp_argv, "mirror", "sync", "--all", "--quiet"]
    state_dir = guard_state_dir()

    if plat == "darwin":
        agents_dir = (launch_agents_dir or (Path.home() / "Library" / "LaunchAgents")).expanduser()
        plist_path = agents_dir / f"{MACOS_LAUNCHD_LABEL}.plist"
        plist_obj = {
            "Label": MACOS_LAUNCHD_LABEL,
            "ProgramArguments": sync_argv,
            "RunAtLoad": True,
            "StartInterval": interval,
            "StandardOutPath": str(state_dir / "daemon.stdout.log"),
            "StandardErrorPath": str(state_dir / "daemon.stderr.log"),
        }
        if dry_run:
            return {
                "platform": "darwin",
                "label": MACOS_LAUNCHD_LABEL,
                "plist_path": str(plist_path),
                "program_arguments": sync_argv,
                "interval_seconds": interval,
                "dry_run": True,
            }
        state_dir.mkdir(parents=True, exist_ok=True)
        agents_dir.mkdir(parents=True, exist_ok=True)
        plist_bytes = plistlib.dumps(plist_obj, fmt=plistlib.FMT_XML, sort_keys=False)
        plist_path.write_bytes(plist_bytes)

        loaded = False
        load_detail = ""
        if load_service:
            uid = os.getuid()
            domain = f"gui/{uid}"
            subprocess.run(
                ["launchctl", "bootout", f"{domain}/{MACOS_LAUNCHD_LABEL}"],
                capture_output=True,
                text=True,
                check=False,
            )
            boot = subprocess.run(
                ["launchctl", "bootstrap", domain, str(plist_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            if boot.returncode == 0:
                loaded = True
            else:
                legacy = subprocess.run(
                    ["launchctl", "load", "-w", str(plist_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                loaded = legacy.returncode == 0
                load_detail = (boot.stderr or legacy.stderr or "").strip()
        return {
            "platform": "darwin",
            "label": MACOS_LAUNCHD_LABEL,
            "plist_path": str(plist_path),
            "program_arguments": sync_argv,
            "interval_seconds": interval,
            "loaded": loaded,
            **({"detail": load_detail} if load_detail else {}),
        }

    # Linux systemd --user timer
    unit_dir = (systemd_user_dir or (Path.home() / ".config" / "systemd" / "user")).expanduser()
    service_path = unit_dir / SYSTEMD_SERVICE_NAME
    timer_path = unit_dir / SYSTEMD_TIMER_NAME
    exec_start = " ".join(shlex.quote(arg) for arg in sync_argv)
    service_content = (
        "[Unit]\n"
        "Description=DCP local main mirror safe fast-forward sync\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"ExecStart={exec_start}\n"
    )
    timer_content = (
        "[Unit]\n"
        "Description=Periodic DCP local main mirror sync\n\n"
        "[Timer]\n"
        "OnBootSec=30s\n"
        f"OnUnitActiveSec={interval}s\n"
        "Persistent=true\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    if dry_run:
        return {
            "platform": "linux",
            "service_path": str(service_path),
            "timer_path": str(timer_path),
            "exec_start": exec_start,
            "interval_seconds": interval,
            "dry_run": True,
        }
    unit_dir.mkdir(parents=True, exist_ok=True)
    service_path.write_text(service_content, encoding="utf-8")
    timer_path.write_text(timer_content, encoding="utf-8")
    loaded = False
    load_detail = ""
    if load_service:
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, check=False)
        en = subprocess.run(
            ["systemctl", "--user", "enable", "--now", SYSTEMD_TIMER_NAME],
            capture_output=True,
            text=True,
            check=False,
        )
        loaded = en.returncode == 0
        load_detail = (en.stderr or "").strip()
    return {
        "platform": "linux",
        "service_path": str(service_path),
        "timer_path": str(timer_path),
        "exec_start": exec_start,
        "interval_seconds": interval,
        "loaded": loaded,
        **({"detail": load_detail} if load_detail else {}),
    }


def uninstall_mirror_daemon(
    *,
    platform_override: str | None = None,
    launch_agents_dir: Path | None = None,
    systemd_user_dir: Path | None = None,
    unload_service: bool = True,
) -> dict[str, Any]:
    plat = platform_override or sys.platform
    if plat == "darwin":
        agents_dir = (launch_agents_dir or (Path.home() / "Library" / "LaunchAgents")).expanduser()
        plist_path = agents_dir / f"{MACOS_LAUNCHD_LABEL}.plist"
        if unload_service and plist_path.exists():
            uid = os.getuid()
            subprocess.run(
                ["launchctl", "bootout", f"gui/{uid}/{MACOS_LAUNCHD_LABEL}"],
                capture_output=True,
                check=False,
            )
        removed = False
        if plist_path.exists():
            plist_path.unlink(missing_ok=True)
            removed = True
        return {"platform": "darwin", "plist_path": str(plist_path), "removed": removed}

    unit_dir = (systemd_user_dir or (Path.home() / ".config" / "systemd" / "user")).expanduser()
    service_path = unit_dir / SYSTEMD_SERVICE_NAME
    timer_path = unit_dir / SYSTEMD_TIMER_NAME
    if unload_service:
        subprocess.run(
            ["systemctl", "--user", "disable", "--now", SYSTEMD_TIMER_NAME],
            capture_output=True,
            check=False,
        )
    removed = False
    for p in (timer_path, service_path):
        if p.exists():
            p.unlink(missing_ok=True)
            removed = True
    if unload_service and removed:
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, check=False)
    return {
        "platform": "linux",
        "service_path": str(service_path),
        "timer_path": str(timer_path),
        "removed": removed,
    }


def get_daemon_status(
    *,
    platform_override: str | None = None,
    launch_agents_dir: Path | None = None,
    systemd_user_dir: Path | None = None,
    check_runtime: bool = True,
) -> dict[str, Any]:
    import plistlib

    plat = platform_override or sys.platform
    if plat == "darwin":
        agents_dir = (launch_agents_dir or (Path.home() / "Library" / "LaunchAgents")).expanduser()
        plist_path = agents_dir / f"{MACOS_LAUNCHD_LABEL}.plist"
        installed = plist_path.is_file()
        interval: int | None = None
        if installed:
            try:
                data = plistlib.loads(plist_path.read_bytes())
                if isinstance(data, dict) and isinstance(data.get("StartInterval"), int):
                    interval = data["StartInterval"]
            except Exception:
                pass
        loaded: bool | None = None
        if check_runtime and installed:
            try:
                proc = subprocess.run(
                    ["launchctl", "print", f"gui/{os.getuid()}/{MACOS_LAUNCHD_LABEL}"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                loaded = proc.returncode == 0
            except (OSError, subprocess.SubprocessError):
                loaded = False
        return {
            "platform": "darwin",
            "label": MACOS_LAUNCHD_LABEL,
            "path": str(plist_path),
            "installed": installed,
            "loaded": loaded,
            "interval_seconds": interval,
        }

    unit_dir = (systemd_user_dir or (Path.home() / ".config" / "systemd" / "user")).expanduser()
    service_path = unit_dir / SYSTEMD_SERVICE_NAME
    timer_path = unit_dir / SYSTEMD_TIMER_NAME
    installed = service_path.is_file() and timer_path.is_file()
    loaded = None
    if check_runtime and installed:
        try:
            proc = subprocess.run(
                ["systemctl", "--user", "is-active", SYSTEMD_TIMER_NAME],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            loaded = proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            loaded = False
    return {
        "platform": "linux",
        "service_path": str(service_path),
        "timer_path": str(timer_path),
        "installed": installed,
        "loaded": loaded,
    }


# ---------------------------------------------------------------------------
# Layer 2: Zero-network, multi-project, cross-host SessionStart guard (<100ms)
# ---------------------------------------------------------------------------


def find_workspace_root(start: Path, guard_file_names: set[str]) -> Path | None:
    """Locate the nearest guarded workspace containing the starting path."""
    try:
        cur = start.resolve()
    except OSError:
        return None
    if cur.is_file():
        cur = cur.parent
    try:
        home = Path.home().resolve()
    except OSError:
        home = Path("/")
    for _ in range(10):
        if (
            (cur / ".dcp.toml").is_file()
            or (cur / ".dcp.json").is_file()
            or (cur / ".git").exists()
            or any((cur / gf).is_file() for gf in guard_file_names)
        ):
            return cur
        if cur == home or cur.parent == cur:
            break
        cur = cur.parent
    return None


def _match_workspace_to_project(
    root: Path,
    projects: dict[str, dict[str, Any]],
) -> tuple[str, dict[str, Any]] | None:
    if not projects:
        return None
    try:
        root_resolved = root.resolve()
    except OSError:
        root_resolved = root

    # 1. Exact mirror repo path match
    for pid, entry in projects.items():
        try:
            mirror_resolved = Path(entry["mirror_repo_path"]).expanduser().resolve()
        except OSError:
            continue
        if root_resolved == mirror_resolved:
            return pid, entry

    # 2. Local .dcp.toml / .dcp.json explicit project declaration
    local_doc = read_local_dcp_file(root_resolved)
    if local_doc:
        decl_pid = local_doc.get("project_id")
        if not isinstance(decl_pid, str) or not decl_pid.strip():
            proj_field = local_doc.get("project")
            if isinstance(proj_field, str):
                decl_pid = proj_field
            elif isinstance(proj_field, dict):
                decl_pid = proj_field.get("id") or proj_field.get("project_id")
        if isinstance(decl_pid, str) and decl_pid.strip() in projects:
            pid = decl_pid.strip()
            merged = dict(projects[pid])
            if isinstance(local_doc.get("workspace_guard"), dict):
                wg = parse_workspace_guard_config(
                    local_doc,
                    default_branch=merged["main_branch"],
                    default_remote=merged["canonical_remote"],
                )
                merged.update(wg)
            return pid, merged

    # 3. `.git` file `gitdir:` pointer — works even for pruned/broken orphan worktrees!
    dot_git = root_resolved / ".git"
    if dot_git.is_file():
        primary = _primary_repo_from_git_file(dot_git)
        if primary is not None:
            try:
                primary_res = primary.resolve()
            except OSError:
                primary_res = primary
            for pid, entry in projects.items():
                try:
                    mirror_res = Path(entry["mirror_repo_path"]).expanduser().resolve()
                except OSError:
                    continue
                if primary_res == mirror_res:
                    return pid, entry

    # 4. Git remote URL match against cached remote_urls
    if dot_git.exists():
        ws_remotes = extract_git_remotes(root_resolved)
        if ws_remotes:
            urls = {pid: entry.get("remote_urls") or extract_git_remotes(Path(entry["mirror_repo_path"])).values()
                    for pid, entry in projects.items()}
            if matched := match_urls(urls, ws_remotes.values(), "mirror project"):
                return matched, projects[matched]

    # 5. Path token fallback for broken/stripped worktrees that still retain guard files or .git
    root_str = str(root_resolved).lower()
    for pid, entry in projects.items():
        guard_files = entry.get("guard_files") or list(DEFAULT_GUARD_FILES)
        if not (dot_git.exists() or any((root_resolved / gf).is_file() for gf in guard_files)):
            continue
        mirror_name = Path(entry["mirror_repo_path"]).name.lower()
        tokens = {t for t in (pid.lower(), mirror_name) if len(t) >= 2}
        for tok in tokens:
            pat = rf"(^|[-_/\\]){re.escape(tok)}($|[-_/\\])"
            if re.search(pat, root_str):
                return pid, entry

    return None


def _canonical_snapshot(
    entry: dict[str, Any],
) -> tuple[str, dict[str, tuple[bytes, str]]] | None:
    mirror_dir = Path(entry["mirror_repo_path"]).expanduser()
    if not (mirror_dir / ".git").exists():
        return None
    canonical_ref = f"{entry['canonical_remote']}/{entry['main_branch']}"
    sha_res = _git_bytes(mirror_dir, "rev-parse", canonical_ref, timeout=2)
    if sha_res.returncode != 0:
        return None
    canonical_sha = sha_res.stdout.decode("utf-8", errors="ignore").strip()
    if not canonical_sha:
        return None

    files_map: dict[str, tuple[bytes, str]] = {}
    for rel in _normalize_guard_files(entry.get("guard_files")):
        show_res = _git_bytes(mirror_dir, "show", f"{canonical_ref}:{rel}", timeout=2)
        if show_res.returncode == 0:
            raw_bytes = show_res.stdout
            files_map[rel] = (raw_bytes, hashlib.sha256(raw_bytes).hexdigest())
    return canonical_sha, files_map


def _inspect_workspace_against_canonical(
    root: Path,
    entry: dict[str, Any],
    canonical_sha: str,
    canonical_files: dict[str, tuple[bytes, str]],
) -> dict[str, Any]:
    mirror_dir = Path(entry["mirror_repo_path"]).expanduser()
    canonical_ref = f"{entry['canonical_remote']}/{entry['main_branch']}"

    missing_files: list[str] = []
    stale_files: list[str] = []
    for rel, (_, canon_hash) in canonical_files.items():
        fp = root / rel
        if not fp.is_file():
            missing_files.append(rel)
            continue
        try:
            ws_hash = hashlib.sha256(fp.read_bytes()).hexdigest()
            if ws_hash != canon_hash:
                stale_files.append(rel)
        except OSError:
            missing_files.append(rel)

    head_res = _git_bytes(root, "rev-parse", "HEAD", timeout=2)
    broken_git = head_res.returncode != 0
    ws_head = "" if broken_git else head_res.stdout.decode("utf-8", errors="ignore").strip()

    behind_count: int | None = None
    if ws_head and ws_head != canonical_sha:
        cnt = _git_bytes(mirror_dir, "rev-list", "--count", f"{ws_head}..{canonical_sha}", timeout=2)
        if cnt.returncode == 0:
            try:
                behind_count = int(cnt.stdout.decode().strip())
            except ValueError:
                behind_count = None
        else:
            cnt2 = _git_bytes(root, "rev-list", "--count", f"HEAD..{canonical_ref}", timeout=2)
            if cnt2.returncode == 0:
                try:
                    behind_count = int(cnt2.stdout.decode().strip())
                except ValueError:
                    behind_count = None
    elif ws_head == canonical_sha:
        behind_count = 0

    return {
        "project_id": entry["project_id"],
        "root": str(root),
        "mirror_repo_path": str(mirror_dir),
        "canonical_ref": canonical_ref,
        "canonical_sha": canonical_sha,
        "behind_warn_commits": int(entry.get("behind_warn_commits", DEFAULT_BEHIND_WARN_COMMITS)),
        "missing_files": missing_files,
        "stale_files": stale_files,
        "broken_git": broken_git,
        "ws_head": ws_head,
        "behind_count": behind_count,
    }


def inspect_workspace_freshness(
    payload: dict[str, Any],
    *,
    mirrors_path: Path | None = None,
    cwd_fallback: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, tuple[str, dict[str, tuple[bytes, str]]]]] | None:
    projects = load_mirrors_registry(mirrors_path)
    if not projects:
        return None
    all_guard_files = {gf for e in projects.values() for gf in _normalize_guard_files(e.get("guard_files"))}
    candidates = [Path(p) for p in (payload.get("workspacePaths") or ()) if isinstance(p, str) and p.strip()]
    if isinstance(payload.get("cwd"), str) and payload["cwd"].strip():
        candidates.append(Path(payload["cwd"]))
    if not candidates:
        candidates.append(cwd_fallback or Path.cwd())

    matched: list[tuple[Path, dict[str, Any]]] = []
    seen_roots: set[Path] = set()
    for cand in candidates:
        root = find_workspace_root(cand, all_guard_files)
        if root is None or root in seen_roots:
            continue
        try:
            hit = _match_workspace_to_project(root, projects)
        except ValueError:
            continue
        if hit is not None:
            seen_roots.add(root)
            matched.append((root, hit[1]))
    if not matched:
        return None

    snapshots: dict[str, tuple[str, dict[str, tuple[bytes, str]]]] = {}
    findings: list[dict[str, Any]] = []
    for root, entry in matched:
        pid = entry["project_id"]
        if pid not in snapshots:
            snap = _canonical_snapshot(entry)
            if snap is None:
                continue
            snapshots[pid] = snap
        canon_sha, canon_files = snapshots[pid]
        findings.append(_inspect_workspace_against_canonical(root, entry, canon_sha, canon_files))
    return (findings, snapshots) if findings else None


def evaluate_session_start(
    payload: dict[str, Any],
    *,
    host: str | None = None,
    mirrors_path: Path | None = None,
    cwd_fallback: Path | None = None,
) -> dict[str, Any]:
    inspected = inspect_workspace_freshness(payload, mirrors_path=mirrors_path, cwd_fallback=cwd_fallback)
    if inspected is None:
        return {}
    findings, snapshots = inspected
    event_name = resolve_guard_event_name(payload, default="SessionStart")
    message = _build_session_start_message(findings, snapshots)
    record_session_guard_injection(
        payload,
        guard_content_fingerprint(findings, snapshots) if message else "",
        host=host,
        event_name=event_name,
    )
    if not message:
        return {}
    from ..harnesses.registry import hook_host

    return hook_host(host, payload).hooks.format_guard(event_name, message)


def run_session_start_cli(argv: list[str]) -> int:
    """Fast-path CLI handler for `dcp hook session-start` (always fail-open, exit 0)."""
    try:
        host: str | None = None
        mirrors_file: Path | None = None
        i = 0
        while i < len(argv):
            tok = argv[i]
            if tok in ("-h", "--help"):
                print("usage: dcp hook session-start [--host HARNESS] [--mirrors-file PATH]")
                return 0
            if tok == "--host" and i + 1 < len(argv):
                val = argv[i + 1].strip().lower()
                host = val
                i += 2
                continue
            if tok.startswith("--host="):
                val = tok.split("=", 1)[1].strip().lower()
                host = val
                i += 1
                continue
            if tok == "--mirrors-file" and i + 1 < len(argv):
                mirrors_file = Path(argv[i + 1])
                i += 2
                continue
            if tok.startswith("--mirrors-file="):
                mirrors_file = Path(tok.split("=", 1)[1])
                i += 1
                continue
            i += 1

        raw = ""
        if not sys.stdin.isatty():
            raw = sys.stdin.read().strip()
        payload: dict[str, Any] = {}
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    payload = parsed
            except json.JSONDecodeError:
                payload = {}

        out = evaluate_session_start(payload, host=host, mirrors_path=mirrors_file)
        print(json.dumps(out, ensure_ascii=False))
        return 0
    except Exception:
        print("{}")
        return 0


# ---------------------------------------------------------------------------
# Layer 2b: Lightweight, fail-open `dcp hook task-watch` (linked-worktree safe)
# ---------------------------------------------------------------------------

DEFAULT_TASK_WATCH_CACHE_SECONDS = 15.0
DEFAULT_TASK_WATCH_TIMEOUT_SECONDS = 0.35
DEFAULT_TASK_WATCH_REMIND_COOLDOWN_SECONDS = 180.0


def _resolve_git_meta_path(filename: str, cwd: Path | None = None, *, timeout: float = 2) -> Path | None:
    """Resolve a git-directory metadata file safely for both main checkouts and linked worktrees."""
    start = (cwd or Path.cwd()).resolve()
    proc = _git_text(start, "rev-parse", "--git-path", filename, timeout=timeout)
    if proc.returncode != 0:
        return None
    raw = proc.stdout.strip()
    if not raw:
        return None
    p = Path(raw)
    return p if p.is_absolute() else (start / p).resolve()


@contextmanager
def _claim_pointer_lock(path: Path, *, blocking: bool = True) -> Iterator[None]:
    # Lock a stable sibling: atomic publication replaces the pointer's inode.
    import fcntl

    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def write_local_claim_state(
    project_id: str,
    task_id: str,
    claim_token: str,
    *,
    claimed_at: float | None = None,
    owner_thread: str | None = None,
    owner_gen: int | None = None,
    owner_harness: str | None = None,
    acked_spec_rev: int = 1,
    interfaces: dict | None = None,
    cwd: Path | None = None,
) -> Path | None:
    """Best-effort persist active claim pointer inside the current worktree's git dir."""
    try:
        claim_path = _resolve_git_meta_path("dcp-claim.json", cwd=cwd)
        if claim_path is None:
            return None
        payload = {
            "project_id": str(project_id),
            "task_id": str(task_id),
            "claim_token": str(claim_token),
            "claimed_at": claimed_at,
            "owner_thread": owner_thread,
            "owner_gen": owner_gen,
            "owner_harness": owner_harness,
            "acked_spec_rev": max(1, int(acked_spec_rev)),
            "updated_at": _utc_now_iso(),
        }
        with _claim_pointer_lock(claim_path):
            try:
                current = load_json_dict(claim_path)
            except ValueError:
                current = {}
            if _claim_identity(current) == _claim_identity(payload):
                for key in ("last_notified_review_fingerprint", "interface_snapshot", "owner_gen", "owner_harness"):
                    if current.get(key) and not payload.get(key):
                        payload[key] = current[key]
            if interfaces and "interface_snapshot" not in payload:
                payload["interface_snapshot"] = interface_snapshot(interfaces)
            atomic_write_json(claim_path, payload)
        return claim_path
    except Exception:
        return None


def read_local_claim_state(cwd: Path | None = None) -> dict[str, Any] | None:
    """Read active claim pointer from the current worktree's git dir (linked-worktree safe)."""
    try:
        claim_path = _resolve_git_meta_path("dcp-claim.json", cwd=cwd)
        if claim_path is None or not claim_path.is_file():
            return None
        data = json.loads(claim_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        if not data.get("project_id") or not data.get("task_id") or not data.get("claim_token"):
            return None
        return data
    except Exception:
        return None


def bind_task_claim(
    project_id: str, task: dict[str, Any], *, cwd: Path | None = None,
    explicit: bool = False, claiming: bool = False,
) -> Path | None:
    """Bind an active server snapshot to its checkout; plain context reads are observational elsewhere."""
    tid, token = task.get("task_id"), task.get("claim_token")
    if (task.get("project_id") != project_id or not tid or not token
            or task.get("state") not in ("claimed", "verifying")):
        return None
    repo = (cwd or Path.cwd()).expanduser().resolve()
    if not repo.is_dir():
        return None
    from .client import _find_git_toplevel, _read_project_from_local_config

    if not explicit:
        branch = f"refs/heads/dcp/{_safe_filename(tid).lower()}"
        listing = _git_text(repo, "worktree", "list", "--porcelain")
        for entry in _parse_worktree_porcelain(listing.stdout):
            target = Path(entry["path"]).resolve()
            if entry.get("branch") == branch and (claiming or repo.is_relative_to(target)):
                repo = target
                break
        else:
            if not claiming:
                current = read_local_claim_state(repo) or {}
                if (current.get("project_id"), current.get("task_id")) != (project_id, tid):
                    return None
    top = _find_git_toplevel(repo)
    if top is None or _read_project_from_local_config(repo, top) not in (None, project_id):
        return None
    # An ordinary context read must never silently transfer a previous worktree
    # to a different claim, even if it reused the same task ID or branch name.
    if not claiming and not explicit and (prior := read_local_claim_state(repo)):
        if (prior["project_id"], prior["task_id"], prior["claim_token"]) != (project_id, tid, token):
            return None
    notes = task.get("notes") or task.get("context") or {}
    return write_local_claim_state(
        project_id, tid, token, cwd=repo, interfaces=task.get("interface_contracts"),
        claimed_at=task.get("claimed_at", notes.get("claimed_at")),
        owner_thread=task.get("owner_thread") or notes.get("last_owner_thread"),
        owner_gen=task.get("owner_gen", notes.get("owner_gen")),
        owner_harness=task.get("owner_harness", notes.get("last_owner_harness")),
        acked_spec_rev=task.get("acked_spec_rev") or notes.get("claim_spec_rev") or notes.get("spec_rev") or 1,
    )


def update_local_claim_ack_rev(
    project_id: str,
    task_id: str,
    acked_spec_rev: int,
    *,
    claim_token: str | None = None,
    cwd: Path | None = None,
) -> None:
    """Advance local `acked_spec_rev` when the worktree's claim matches `(project_id, task_id)`."""
    try:
        claim_path = _resolve_git_meta_path("dcp-claim.json", cwd=cwd)
        if claim_path is None or not claim_path.is_file():
            return
        with _claim_pointer_lock(claim_path):
            data = json.loads(claim_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            if (data.get("project_id") == project_id and data.get("task_id") == task_id
                    and (claim_token is None or data.get("claim_token") == claim_token)):
                data["acked_spec_rev"] = max(1, int(acked_spec_rev))
                data["updated_at"] = _utc_now_iso()
                atomic_write_json(claim_path, data)
    except Exception:
        pass


def clear_local_claim_state(
    *,
    project_id: str | None = None,
    task_id: str | None = None,
    cwd: Path | None = None,
) -> None:
    try:
        claim_path = _resolve_git_meta_path("dcp-claim.json", cwd=cwd)
        if claim_path is None or not claim_path.is_file():
            return
        with _claim_pointer_lock(claim_path):
            if project_id or task_id:
                data = json.loads(claim_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    if project_id and data.get("project_id") != project_id:
                        return
                    if task_id and data.get("task_id") != task_id:
                        return
            claim_path.unlink(missing_ok=True)
    except Exception:
        pass


class _TaskWatchReadError(ValueError):
    """A diagnostic safe to persist without including credentials or server data."""


def _resolve_task_watch_endpoint(
    *,
    config_path: Path | None = None,
    core_url: str | None = None,
    token_env: str | None = None,
) -> tuple[str | None, str | None]:
    from urllib.parse import urlsplit

    origin, token = read_client_origin_and_token(
        config_path=config_path, core_url=None if config_path else core_url, token_env=token_env
    )
    if not origin:
        return None, None
    parts = urlsplit(origin)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.port == 0:
        raise _TaskWatchReadError("invalid client origin")
    return origin.rstrip("/"), token


def _claim_identity(claim: dict[str, Any]) -> str:
    fields = [claim.get(k) for k in ("project_id", "task_id", "claim_token", "claimed_at")]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def _rework_watch_notice(
    ctx: dict[str, Any], claim: dict[str, Any], session: str | None, target: SimpleNamespace,
) -> dict[str, str]:
    # A returned task has released its claim token. Verify its last owner and
    # discard feedback that predates the worktree's claim.
    notes = ctx.get("notes") or {}
    owner = notes.get("last_owner_thread") or ctx.get("last_owner_thread")
    if not session or session != owner or claim.get("owner_thread") not in (None, owner):
        return {}
    review = ctx.get("review_feedback") or notes.get("review_feedback") or {}
    fingerprint = review.get("review_fingerprint") or review.get("commit_sha")
    if not fingerprint or review.get("verdict", "reject") != "reject":
        return {}
    if review.get("at") is not None and float(review["at"]) < (claim.get("claimed_at") or 0):
        return {}
    findings = [f for f in review.get("findings") or [] if isinstance(f, dict)
                and f.get("status") not in ("resolved", "closed")]
    first = findings[0] if findings else {}
    detail = first.get("detail") or first.get("summary") or next(iter(review.get("summaries") or []), "查看验收反馈")
    summary = " ".join(str(detail).split())[:160]
    pid, tid = claim["project_id"], claim["task_id"]
    cmd = task_command(target, pid, tid, "context")
    return {"fingerprint": fingerprint, "message": f"[DCP 验收打回] {tid} · {len(findings)} 项：{summary} · {cmd}"}


def _fetch_watch_context(
    claim: dict[str, Any], target: SimpleNamespace, timeout: float, checked_ready_update: float | None = None,
    session: str | None = None,
) -> dict[str, Any]:
    from urllib.parse import quote
    from urllib.request import Request, urlopen

    url, token = _resolve_task_watch_endpoint(
        config_path=target.config, core_url=target.core_url, token_env=target.token_env,
    )
    if not url:
        raise _TaskWatchReadError("client config unavailable")
    pid, tid = (quote(claim[k], safe="") for k in ("project_id", "task_id"))
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    def _get(endpoint: str) -> dict[str, Any]:
        req = Request(f"{url}/v1/projects/{pid}/tasks/{tid}/{endpoint}", headers=headers)
        with urlopen(req, timeout=timeout) as response:
            raw = json.load(response)
        if not isinstance(raw, dict):
            raise _TaskWatchReadError("unexpected task context")
        return raw

    # Prefer lightweight `/spec-rev` (~1 KB); fall back to `/context` on older servers lacking claim identity fields.
    raw = _get("spec-rev")
    ctx = raw["context"] if isinstance(raw.get("context"), dict) else raw
    ready = ctx.get("state") in ("ready", "pending")
    updated = ctx.get("updated_at") if ready else None
    if ready and (not session or claim.get("owner_thread") not in (None, session)):
        return {"stale": True}
    if (ready and updated is not None and updated == checked_ready_update
            and ctx.get("project_id") == claim["project_id"] and ctx.get("task_id") == claim["task_id"]):
        return {"stale": True, "checked_ready_update": updated}
    if "claim_token" not in ctx or (ready and "review_feedback" not in ctx):
        fallback = _get("context").get("context")
        if not isinstance(fallback, dict):
            raise _TaskWatchReadError("unexpected task context")
        ctx = fallback
    if ctx.get("project_id") != claim["project_id"] or ctx.get("task_id") != claim["task_id"]:
        raise _TaskWatchReadError("unexpected task context")
    if ctx.get("state") in ("ready", "pending") and not ctx.get("claim_token"):
        return {
            "stale": True, "checked_ready_update": updated,
            "rework_notice": _rework_watch_notice(ctx, claim, session, target),
        }
    epoch = ctx.get("claimed_at", (ctx.get("notes") or {}).get("claimed_at"))
    if (
        ctx.get("state") not in ("claimed", "verifying")
        or ctx.get("claim_token") != claim["claim_token"]
        or (claim.get("claimed_at") is not None and epoch != claim["claimed_at"])
    ):
        return {"stale": True}
    return {
        "spec_rev": ctx.get("spec_rev"),
        "acked_spec_rev": ctx.get("acked_spec_rev"),
        "spec_changed": ctx.get("spec_changed"),
        "last_spec_change": ctx.get("last_spec_change"),
        "patrol_guidance": ctx.get("patrol_guidance") or [],
    }


def _read_watch_cache(path: Path, claim: dict[str, Any]) -> dict[str, Any]:
    try:
        cache = load_json_dict(path)
        if cache.get("binding") == _claim_identity(claim):
            return cache
    except (ValueError, OSError):
        pass
    return {}


def format_task_watch_output(host: str, message: str | None, *, event_name: str = "PreToolUse") -> dict[str, Any]:
    from ..harnesses.registry import default_harness_registry
    return default_harness_registry().resolve(host).hooks.format_guard(event_name, message)


def _mark_rework_notified(path: Path, claim: dict[str, Any], fingerprint: str) -> bool:
    """Concurrent PreToolUse hooks may observe the same rejection."""
    try:
        with _claim_pointer_lock(path, blocking=False):
            current = load_json_dict(path)
            if _claim_identity(current) != _claim_identity(claim):
                return False
            if current.get("last_notified_review_fingerprint") == fingerprint:
                return False
            current["last_notified_review_fingerprint"] = fingerprint
            atomic_write_json(path, current)
            return True
    except (OSError, ValueError):
        return False


def evaluate_task_watch(
    payload: dict[str, Any],
    *,
    host: str | None = None,
    config_path: Path | None = None,
    core_url: str | None = None,
    token_env: str | None = None,
    mirrors_path: Path | None = None,
    cache_seconds: float = DEFAULT_TASK_WATCH_CACHE_SECONDS,
    timeout_seconds: float = DEFAULT_TASK_WATCH_TIMEOUT_SECONDS,
    remind_cooldown_seconds: float | None = None,
    cwd_fallback: Path | None = None,
) -> dict[str, Any]:
    """Check for workspace guard drift/compaction and task spec updates within the hook deadline."""
    import time

    timeout = max(0.001, min(timeout_seconds, DEFAULT_TASK_WATCH_TIMEOUT_SECONDS))
    eff_remind_cooldown = (
        max(0.0, float(remind_cooldown_seconds))
        if remind_cooldown_seconds is not None
        else (0.0 if cache_seconds == 0 else DEFAULT_TASK_WATCH_REMIND_COOLDOWN_SECONDS)
    )
    deadline = time.monotonic() + timeout
    raw_cwd = payload.get("cwd")
    if not raw_cwd and isinstance(payload.get("workspacePaths"), list) and payload["workspacePaths"]:
        raw_cwd = payload["workspacePaths"][0]
    work_dir = Path(str(raw_cwd)).expanduser() if raw_cwd else (cwd_fallback or Path.cwd())
    from ..harnesses.registry import hook_host
    adapter = hook_host(host, payload)
    eff_host = adapter.name
    session = adapter.identity.resolve_session_from_hook(payload)
    if not session and not any(k in payload for k in ("session_id", "conversationId", "thread_id", "agent_id")):
        session = adapter.identity.resolve_session_from_env(os.environ)
    event_name = str(payload.get("hook_event_name") or payload.get("hookEventName") or "PreToolUse")
    guard_msg = evaluate_guard_watch_message(
        payload, host=eff_host, mirrors_path=mirrors_path, cwd_fallback=work_dir, cache_seconds=cache_seconds
    )

    def _emit_combined(task_msg: str | None = None) -> dict[str, Any]:
        parts = [p for p in (guard_msg, task_msg) if p]
        return format_task_watch_output(eff_host, "\n\n".join(parts), event_name=event_name) if parts else {}

    try:
        claim_path = _resolve_git_meta_path("dcp-claim.json", cwd=work_dir, timeout=timeout)
        claim = load_json_dict(claim_path) if claim_path else {}
        if not claim.get("claim_token") or not claim_path:
            return _emit_combined()
        pid, tid = claim["project_id"], claim["task_id"]
        local_ack = max(1, int(claim.get("acked_spec_rev") or 1))
        cache_path = claim_path.with_name("dcp-task-watch-cache.json")
        cache = _read_watch_cache(cache_path, claim)
        now = time.time()
        if cache.get("session") == session and 0 <= now - cache.get("fetched_at", 0) < cache_seconds:
            return _emit_combined()
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
        return _emit_combined()

    # Socket timeouts alone cannot bound DNS resolution or a trickling body.
    # The worker never writes state and cannot keep the hook process alive.
    import threading

    target = SimpleNamespace(config=config_path, core_url=core_url, token_env=token_env, db=None)
    result: dict[str, Any] = {}

    def fetch() -> None:
        try:
            result["data"] = _fetch_watch_context(
                claim, target, timeout,
                cache.get("checked_ready_update") if cache.get("session") == session else None, session,
            )
        except Exception as exc:
            # Never persist credentials or arbitrary response text.
            result["error"] = type(exc).__name__
            if getattr(exc, "code", None):
                result["error"] += f" {exc.code}"
            elif isinstance(exc, _TaskWatchReadError):
                result["error"] = str(exc)
            elif getattr(exc, "reason", None):
                result["error"] += f" ({type(exc.reason).__name__})"

    worker = threading.Thread(target=fetch, daemon=True)
    worker.start()
    worker.join(max(0, deadline - time.monotonic()))
    error = "timeout" if worker.is_alive() else result.get("error")
    spec_data = result.get("data") or {}
    cache_out: dict[str, Any] = {
        "binding": _claim_identity(claim),
        "session": session,
        "fetched_at": now,
        "consecutive_failures": cache.get("consecutive_failures", 0) + 1 if error else 0,
        "last_failure_reason": error,
        "stale": bool(spec_data.get("stale")),
    }
    if cache.get("last_notified_rev") is not None:
        cache_out["last_notified_rev"] = cache.get("last_notified_rev")
        cache_out["last_notified_at"] = cache.get("last_notified_at")

    def _persist_cache() -> bool:
        try:
            if _claim_identity(load_json_dict(claim_path)) != _claim_identity(claim):
                return False
            atomic_write_json(cache_path, cache_out)
            return True
        except (ValueError, OSError):
            return False

    notice = spec_data.get("rework_notice")
    if notice and not error and notice["fingerprint"] != claim.get("last_notified_review_fingerprint"):
        if not _mark_rework_notified(claim_path, claim, notice["fingerprint"]):
            return _emit_combined()
        cache_out["checked_ready_update"] = spec_data.get("checked_ready_update")
        _persist_cache()
        return _emit_combined(notice["message"])
    if spec_data.get("checked_ready_update") is not None:
        cache_out["checked_ready_update"] = spec_data["checked_ready_update"]
    if error or spec_data.get("stale"):
        _persist_cache()
        return _emit_combined()

    remote_rev = int(spec_data.get("spec_rev") or 1)
    remote_ack = int(spec_data.get("acked_spec_rev") or remote_rev)
    effective_ack = min(local_ack, remote_ack)
    if not (bool(spec_data.get("spec_changed")) or remote_rev > effective_ack):
        cache_out.pop("last_notified_rev", None)
        cache_out.pop("last_notified_at", None)
        _persist_cache()
        return _emit_combined()

    if eff_remind_cooldown > 0 and cache.get("last_notified_rev") == remote_rev:
        last_notified_at = cache.get("last_notified_at")
        if isinstance(last_notified_at, (int, float)) and 0 <= now - float(last_notified_at) < eff_remind_cooldown:
            _persist_cache()
            return _emit_combined()

    cache_out["last_notified_rev"] = remote_rev
    cache_out["last_notified_at"] = now
    if not _persist_cache():
        return _emit_combined()

    change = spec_data.get("last_spec_change") if isinstance(spec_data.get("last_spec_change"), dict) else {}
    summary = str(change.get("summary") or "任务内容或巡检指导已更新").strip()
    source = str(change.get("source") or "task_update").strip()
    lines = [
        f"[DCP TASK UPDATED rev {effective_ack} -> {remote_rev}] {pid}/{tid} ({source}): {summary}",
    ]
    guidance = [g for g in (spec_data.get("patrol_guidance") or ()) if isinstance(g, dict)]
    if guidance:
        latest = guidance[-1]
        directive = str(latest.get("directive") or "").strip()
        if directive:
            label = "人工决策指导" if latest.get("kind") == "human_decision_guidance" else "最新巡检纠偏（仅供参考，不可削弱 AC 或越界扩路径）"
            lines.append(f"{label}：{directive[:240]}")
        if latest.get("kind") == "release_idle_paths_request" and latest.get("paths"):
            cmd = task_command(target, pid, tid, "release-paths", "--paths", *latest["paths"])
            lines.append(f"建议交还已合入阻塞路径：`{cmd}`")
    lines.append(
        f"请先查看最新要求并确认版本再继续/合入：`{task_command(target, pid, tid, 'context')}` && "
        f"`{ack_command(target, pid, tid, remote_rev, claim['claim_token'])}`"
    )
    return _emit_combined("\n".join(lines))


def run_task_watch_cli(argv: list[str], *, stdin_text: str | None = None) -> int:
    """Fast-path CLI handler for `dcp hook task-watch` (fail-open, exit 0, linked-worktree safe)."""
    try:
        from .watch_options import parse_watch
        args = parse_watch("task-watch", argv)
        raw = stdin_text if stdin_text is not None else ("" if sys.stdin.isatty() else sys.stdin.read().strip())
        payload: dict[str, Any] = {}
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    payload = parsed
            except json.JSONDecodeError:
                payload = {}

        out = evaluate_task_watch(
            payload,
            host=args.host, config_path=getattr(args, "config", None), core_url=getattr(args, "core_url", None),
            token_env=getattr(args, "token_env", None), cache_seconds=args.cache_seconds,
            timeout_seconds=args.timeout, remind_cooldown_seconds=args.remind_cooldown,
        )
    except SystemExit as exc:
        if exc.code == 0:
            return 0
        out = {}
    except Exception:
        out = {}
    print(json.dumps(out, ensure_ascii=False))
    return 0


# ---------------------------------------------------------------------------
# Host Hook Installer / Uninstaller / Read-Only Trust Inspector
# ---------------------------------------------------------------------------


def build_hook_command(host: str, *, dcp_bin: str | None = None, action: str = "session-start") -> str:
    """Build the shell command for a DCP host hook."""
    import shlex

    argv = resolve_dcp_command(dcp_bin)
    cmd_prefix = " ".join(shlex.quote(a) for a in argv)
    return f"{cmd_prefix} hook {action} --host {host}"


def load_json_dict(path: Path) -> dict[str, Any]:
    """Read a configuration object, treating a missing or empty file as empty."""
    if not path.is_file():
        return {}
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return parsed


def install_hooks(
    *,
    hosts: list[str] | tuple[str, ...] = ("antigravity", "codex"),
    dcp_bin: str | None = None,
    antigravity_config: Path | None = None,
    codex_hooks_config: Path | None = None,
    codex_toml_config: Path | None = None,
    claude_config: Path | None = None,
) -> dict[str, Any]:
    return _configure_hosts(hosts, dcp_bin, antigravity_config, codex_hooks_config, claude_config,
                            codex_config=codex_toml_config)


def uninstall_hooks(*, hosts=("antigravity", "codex"), antigravity_config=None, codex_hooks_config=None,
                    claude_config=None):
    return _configure_hosts(hosts, None, antigravity_config, codex_hooks_config, claude_config, remove=True)


def _configure_hosts(hosts, dcp_bin, agy_path, codex_path, claude_path, **options):
    from ..harnesses.registry import default_harness_registry
    registry = default_harness_registry()
    overrides = {"antigravity": agy_path, "codex": codex_path, "claude-code": claude_path}
    results = []
    for name in hosts:
        host = registry.resolve(name)
        path = overrides.get(host.name) or host.hooks.path
        commands = {a: build_hook_command(host.name, dcp_bin=dcp_bin, action=a)
                    for a in host.hooks.guard_actions}
        results.append(host.hooks.configure(path, commands, **options))
    return {"results": results}


def _task_watch_health(**client_options: Any) -> dict[str, Any]:
    claim = read_local_claim_state()
    health = {"bound": bool(claim), "config_resolved": False, "token_resolved": False,
              "consecutive_failures": 0, "last_failure_reason": None, "stale": False}
    try:
        url, token = _resolve_task_watch_endpoint(**client_options)
        health.update(config_resolved=bool(url), token_resolved=bool(token))
    except (OSError, ValueError) as exc:
        health["config_error"] = type(exc).__name__
    if claim:
        health.update({k: claim.get(k) for k in ("project_id", "task_id", "claimed_at")})
        path = _resolve_git_meta_path("dcp-task-watch-cache.json")
        if path:
            cache = _read_watch_cache(path, claim)
            health.update({k: cache[k] for k in ("consecutive_failures", "last_failure_reason", "stale") if k in cache})
    return health


def inspect_hooks(
    *,
    config_path: Path | None = None,
    core_url: str | None = None,
    token_env: str | None = None,
    antigravity_config: Path | None = None,
    codex_hooks_config: Path | None = None,
    codex_toml_config: Path | None = None,
    claude_config: Path | None = None,
) -> dict[str, Any]:
    from ..harnesses.registry import default_harness_registry
    registry = default_harness_registry()
    configs = {"antigravity": antigravity_config, "codex": codex_hooks_config, "claude-code": claude_config}
    out = {}
    for host in registry.hook_harnesses():
        name, hooks = host.name, host.hooks
        path = configs.get(name) or hooks.path
        try:
            out[name] = hooks.inspect(path, hooks.guard_actions, codex_config=codex_toml_config)
        except (ValueError, OSError, AttributeError, TypeError) as exc:
            out[name] = {"path": str(path), "error": str(exc), "installed": False,
                         "task_watch": {"installed": False}}
    out["task_watch"] = _task_watch_health(config_path=config_path, core_url=core_url, token_env=token_env)
    return out


# ---------------------------------------------------------------------------
# Worktree lifecycle (`dcp worktree create` & `dcp worktree gc`)
# ---------------------------------------------------------------------------


def _parse_worktree_porcelain(text: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    cur: dict[str, Any] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            if cur:
                entries.append(cur)
                cur = {}
            continue
        if line.startswith("worktree "):
            cur["path"] = line[len("worktree ") :].strip()
        elif line.startswith("HEAD "):
            cur["head"] = line[len("HEAD ") :].strip()
        elif line.startswith("branch "):
            cur["branch"] = line[len("branch ") :].strip()
        elif line == "detached":
            cur["detached"] = True
        elif line.startswith("prunable"):
            cur["prunable"] = True
        elif line.startswith("locked"):
            cur["locked"] = True
    if cur:
        entries.append(cur)
    return entries


def create_worktree(
    name: str,
    *,
    project_id: str | None = None,
    branch: str | None = None,
    root_dir: Path | None = None,
    hydrate: bool = True,
    hooks: bool = True,
    fetch: bool = True,
    registry_path: Path | None = None,
    cwd: Path | None = None,
) -> dict[str, Any]:
    from . import worktree_env, worktree_hooks

    slug = _safe_filename(name).lower()
    if not slug:
        raise ValueError("worktree name/task_id must be non-empty")

    projects = load_mirrors_registry(registry_path)
    entry: dict[str, Any] | None = None
    if project_id:
        entry = projects.get(project_id)
    else:
        cur = (cwd or Path.cwd()).resolve()
        ws_root = find_workspace_root(cur, set(DEFAULT_GUARD_FILES))
        if ws_root is not None:
            hit = _match_workspace_to_project(ws_root, projects)
            if hit is not None:
                entry = hit[1]
    if entry is None:
        raise ValueError(
            f"no registered local mirror found for project={project_id or '<auto>'}; "
            "run `dcp project init` or `dcp mirror register` first"
        )

    pid = entry["project_id"]
    mirror_dir = Path(entry["mirror_repo_path"]).expanduser().resolve()
    remote_name = entry["canonical_remote"]
    main_branch = entry["main_branch"]
    canonical_ref = f"{remote_name}/{main_branch}"

    if fetch:
        f_res = _git_text(mirror_dir, "fetch", "--quiet", remote_name, main_branch, timeout=30)
        if f_res.returncode != 0:
            raise RuntimeError(
                f"git fetch {remote_name} {main_branch} failed: {(f_res.stderr or f_res.stdout).strip()}"
            )

    base_res = _git_text(mirror_dir, "rev-parse", canonical_ref, timeout=10)
    if base_res.returncode != 0:
        raise RuntimeError(f"unable to resolve {canonical_ref} in {mirror_dir}")
    base_sha = base_res.stdout.strip()

    primary, _ = resolve_primary_repo_root(mirror_dir)
    target_root, settings = worktree_env.configure(primary, read_local_dcp_file(primary), entry, root_dir, hydrate)
    target_root.mkdir(parents=True, exist_ok=True)
    wt_path = target_root / f"{_safe_filename(pid)}-{slug}"
    if wt_path.exists() or wt_path.is_symlink():
        raise RuntimeError(f"worktree destination already exists: {wt_path}")

    eff_branch = str(branch or f"dcp/{slug}").strip()
    config = worktree_hooks.configure(pid, hooks)
    with ExitStack() as lifecycle:
        with worktree_hooks.reserve(wt_path, name, config) as record:
            add_res = _git_text(mirror_dir, "worktree", "add", "--no-track", "-b", eff_branch,
                                str(wt_path), canonical_ref, timeout=30)
            if add_res.returncode != 0:
                raise RuntimeError(f"git worktree add failed: {(add_res.stderr or add_res.stdout).strip()}")
            lifecycle.enter_context(worktree_hooks.checkout_lock(wt_path))

        receipt = {
            "project_id": pid,
            "mirror_repo_path": str(mirror_dir),
            "worktree_path": str(wt_path.resolve()),
            "hydration": worktree_env.hydrate(primary, wt_path, settings, _git_bytes),
            "branch": eff_branch,
            "base_ref": canonical_ref,
            "base_commit": base_sha,
        }
        return worktree_hooks.setup(receipt, record, config, hooks)


def _detached_head_retain_reason(mirror: Path, head: str) -> str:
    if not head:
        return "Detached HEAD is missing; cannot verify a retained ref."
    # Only branches, remote-tracking branches and tags count as retained refs.
    try:
        refs = _git_text(
            mirror, "for-each-ref", "--contains", head, "--count=1", "--format=%(refname)",
            "refs/heads", "refs/remotes", "refs/tags", timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "Could not verify whether a retained ref contains the detached HEAD."
    if refs.returncode != 0:
        return "Could not verify whether a retained ref contains the detached HEAD."
    if not refs.stdout.strip():
        return "No retained ref contains the detached HEAD."
    return ""


def gc_worktrees(
    *,
    project_id: str | None = None,
    stale_commits: int = DEFAULT_BEHIND_WARN_COMMITS,
    apply: bool = False,
    hooks: bool = True,
    force: bool = False,
    registry_path: Path | None = None,
    cwd: Path | None = None,
    landed_grace_seconds: float | None = None,
    prune_orphans: bool = True,
) -> dict[str, Any]:
    import time
    from . import worktree_gc, worktree_hooks

    eff_landed_grace = worktree_gc.parse_landed_grace_seconds(landed_grace_seconds)

    projects = load_mirrors_registry(registry_path)
    if project_id:
        entry = projects.get(project_id)
        if entry is None:
            raise ValueError(f"project '{project_id}' is not registered in local_mirrors.json")
        targets = [entry]
    else:
        targets = [projects[pid] for pid in sorted(projects)]

    cur_cwd = (cwd or Path.cwd()).resolve()
    now_ts = time.time()
    project_reports: list[dict[str, Any]] = []

    for entry in targets:
        pid = entry["project_id"]
        mirror_dir = Path(entry["mirror_repo_path"]).expanduser()
        canonical_ref = f"{entry['canonical_remote']}/{entry['main_branch']}"
        if not (mirror_dir / ".git").exists():
            project_reports.append({"project_id": pid, "status": "mirror_missing", "worktrees": []})
            continue

        mirror_resolved = mirror_dir.resolve()
        configured_root = worktree_gc.configured_worktree_root(mirror_resolved, entry)
        # Count prunable entries before lossless prune
        before_list = _parse_worktree_porcelain(
            _git_text(mirror_resolved, "worktree", "list", "--porcelain", timeout=10).stdout
        )
        prunable_before = sum(1 for item in before_list if item.get("prunable"))
        if apply:
            _git_text(mirror_resolved, "worktree", "prune", "--expire=now", timeout=15)

        canon_res = _git_text(mirror_resolved, "rev-parse", canonical_ref, timeout=10)
        canon_sha = canon_res.stdout.strip() if canon_res.returncode == 0 else ""

        after_list = _parse_worktree_porcelain(
            _git_text(mirror_resolved, "worktree", "list", "--porcelain", timeout=10).stdout
        )
        slots = worktree_hooks.snapshot(prune=apply)
        wt_reports: list[dict[str, Any]] = []

        for item in after_list:
            wt_p = Path(item["path"])
            try:
                wt_resolved = wt_p.resolve()
            except OSError:
                wt_resolved = wt_p
            if wt_resolved == mirror_resolved:
                continue  # Never treat the primary mirror as a linked worktree candidate

            exists = wt_resolved.exists()
            dirty_count = 0
            broken_git = False
            if exists:
                st = _git_text(wt_resolved, "--no-optional-locks", "status", "--porcelain", timeout=10)
                if st.returncode != 0:
                    broken_git = True
                else:
                    dirty_count = len([ln for ln in st.stdout.splitlines() if ln.strip()])

            wt_head = str(item.get("head") or "").strip()
            behind_count: int | None = None
            merged = False
            if wt_head and canon_sha:
                if wt_head == canon_sha:
                    behind_count = 0
                    merged = True
                else:
                    anc = _git_text(
                        mirror_resolved, "merge-base", "--is-ancestor", wt_head, canon_sha, timeout=10
                    )
                    merged = anc.returncode == 0
                    cnt = _git_text(
                        mirror_resolved, "rev-list", "--count", f"{wt_head}..{canon_sha}", timeout=10
                    )
                    if cnt.returncode == 0:
                        try:
                            behind_count = int(cnt.stdout.strip())
                        except ValueError:
                            behind_count = None

            landed_sha, landed_ts = (
                worktree_gc.read_landed_info(wt_resolved, pid) if (exists and not broken_git and wt_head) else (None, None)
            )
            landed_exact_head = bool(landed_sha and wt_head and landed_sha == wt_head)
            landed_ready = landed_exact_head and (
                eff_landed_grace <= 0 or (now_ts - (landed_ts or 0.0)) >= eff_landed_grace
            )

            is_current_cwd = cur_cwd == wt_resolved or wt_resolved in cur_cwd.parents
            locked = bool(item.get("locked", False))
            retain_reason = ""
            if not item.get("branch") and not merged and not landed_exact_head:
                retain_reason = _detached_head_retain_reason(mirror_resolved, wt_head)
            stale = behind_count is not None and behind_count >= stale_commits
            eligible = merged or landed_ready or (stale and not retain_reason)

            removable = (
                exists
                and not broken_git
                and not locked
                and not is_current_cwd
                and dirty_count == 0
                and eligible
            )

            branch = item.get("branch") or ("detached" if item.get("detached") else "")
            lifecycle = worktree_hooks.collect(
                mirror_resolved, wt_resolved, pid, branch, slots.get(str(wt_resolved)),
                remove=apply and removable, enabled=hooks, force=force, git=_git_text,
                configured_root=configured_root,
            )
            wt_reports.append(
                {
                    "path": str(wt_resolved),
                    "branch": branch,
                    "head": wt_head[:12],
                    "behind_count": behind_count,
                    "dirty_files": dirty_count,
                    "merged_into_main": merged,
                    "landed_exact_head": landed_exact_head,
                    "locked": locked,
                    "broken_git": broken_git,
                    "is_current_cwd": is_current_cwd,
                    "removable_candidate": removable,
                    **lifecycle,
                    **({"retain_reason": retain_reason} if retain_reason else {}),
                }
            )

        registered_paths = {mirror_resolved, *(Path(row["path"]) for row in wt_reports if not row["removed"])}
        orphans = (
            worktree_gc.sweep_orphan_worktree_dirs(pid, mirror_resolved, entry, registered_paths, apply=apply)
            if prune_orphans
            else {"root": str(configured_root) if configured_root else None, "candidates": [], "removed_count": 0}
        )
        project_reports.append(
            {
                "project_id": pid,
                "mirror_repo_path": str(mirror_resolved),
                "canonical_ref": canonical_ref,
                "prunable_dead_metadata": prunable_before,
                "pruned_dead_metadata": prunable_before if apply else 0,
                "linked_worktrees": wt_reports,
                "removed_count": sum(row["removed"] for row in wt_reports),
                "orphan_candidates": orphans["candidates"],
                "orphans_removed": orphans["removed_count"],
                "dry_run": not apply,
            }
        )

    return {"apply": apply, "projects": project_reports}


# ---------------------------------------------------------------------------
# Read-only Diagnostics (`dcp doctor`)
# ---------------------------------------------------------------------------


def inspect_mirrors_health(*, registry_path: Path | None = None) -> list[dict[str, Any]]:
    projects = load_mirrors_registry(registry_path)
    out: list[dict[str, Any]] = []
    for pid in sorted(projects):
        entry = projects[pid]
        mirror_dir = Path(entry["mirror_repo_path"]).expanduser()
        canonical_ref = f"{entry['canonical_remote']}/{entry['main_branch']}"
        info: dict[str, Any] = {
            "project_id": pid,
            "mirror_repo_path": str(mirror_dir),
            "canonical_remote": entry["canonical_remote"],
            "main_branch": entry["main_branch"],
            "guard_files": entry["guard_files"],
            "behind_warn_commits": entry["behind_warn_commits"],
            "auto_ff_mirror": entry["auto_ff_mirror"],
            "exists": (mirror_dir / ".git").exists(),
        }
        if not info["exists"]:
            info["healthy"] = False
            info["issue"] = "mirror_repo_missing"
            out.append(info)
            continue

        branch_res = _git_text(mirror_dir, "symbolic-ref", "--quiet", "--short", "HEAD", timeout=5)
        info["branch"] = branch_res.stdout.strip() if branch_res.returncode == 0 else "detached"
        st_res = _git_text(mirror_dir, "status", "--porcelain", "--untracked-files=normal", timeout=5)
        dirty_lines = [ln for ln in st_res.stdout.splitlines() if ln.strip()] if st_res.returncode == 0 else []
        info["clean"] = len(dirty_lines) == 0
        info["dirty_files"] = len(dirty_lines)

        snap = _canonical_snapshot(entry)
        if snap is None:
            info["canonical_ref_exists"] = False
            info["healthy"] = False
            info["issue"] = f"canonical_ref_missing:{canonical_ref}"
        else:
            canon_sha, canon_files = snap
            info["canonical_ref_exists"] = True
            ws = _inspect_workspace_against_canonical(mirror_dir, entry, canon_sha, canon_files)
            info["head_sha"] = ws["ws_head"][:12]
            info["canonical_sha"] = canon_sha[:12]
            info["behind_count"] = ws["behind_count"]
            info["missing_guard_files"] = ws["missing_files"]
            info["stale_guard_files"] = ws["stale_files"]
            stall = evaluate_mirror_dirty_stall(info)
            info.update(stall)
            info["healthy"] = (
                not ws["broken_git"]
                and not ws["missing_files"]
                and not ws["stale_files"]
                and not stall["dirty_stall"]
                and (ws["behind_count"] or 0) < entry["behind_warn_commits"]
            )

        wt_list = _parse_worktree_porcelain(
            _git_text(mirror_dir, "worktree", "list", "--porcelain", timeout=5).stdout
        )
        info["worktree_count"] = max(0, len(wt_list) - 1)
        info["prunable_worktrees"] = sum(1 for item in wt_list if item.get("prunable"))
        out.append(info)
    return out


def run_doctor(
    *,
    config_path: Path | None = None,
    core_url: str | None = None,
    token_env: str | None = None,
    registry_path: Path | None = None,
    antigravity_config: Path | None = None,
    codex_hooks_config: Path | None = None,
    codex_toml_config: Path | None = None,
    claude_config: Path | None = None,
    platform_override: str | None = None,
    launch_agents_dir: Path | None = None,
    systemd_user_dir: Path | None = None,
    check_runtime: bool = True,
) -> dict[str, Any]:
    reg_file = mirrors_registry_path(registry_path)
    mirrors = inspect_mirrors_health(registry_path=registry_path)
    daemon = get_daemon_status(
        platform_override=platform_override,
        launch_agents_dir=launch_agents_dir,
        systemd_user_dir=systemd_user_dir,
        check_runtime=check_runtime,
    )
    hooks = inspect_hooks(
        config_path=config_path, core_url=core_url, token_env=token_env,
        antigravity_config=antigravity_config,
        codex_hooks_config=codex_hooks_config,
        codex_toml_config=codex_toml_config,
        claude_config=claude_config,
    )

    warnings = collect_doctor_guard_warnings(mirrors, hooks, SUPPORTED_HOOK_HOSTS)
    if not daemon.get("installed"):
        warnings.append("Background mirror-sync daemon is not installed. Run `dcp mirror install-daemon`.")
    elif daemon.get("loaded") is False:
        warnings.append("Background mirror-sync daemon is installed but not currently loaded.")
    health = hooks["task_watch"]
    if health["bound"] and (not health["config_resolved"] or health["consecutive_failures"] or health["stale"]):
        warnings.append("Current worktree task-watch binding needs attention. See task_watch diagnostics.")
    client_cfg = _watch_config_path(config_path)
    from .storage_health import inspect_local_storage

    storage = inspect_local_storage(mirrors, registry_path=registry_path)
    return {
        "ok": len(warnings) == 0,
        "registry_path": str(reg_file),
        "client_config": {"path": str(client_cfg), "exists": client_cfg.is_file()},
        "mirrors": mirrors,
        "daemon": daemon,
        "hooks": hooks,
        "task_watch": health,
        "storage": storage,
        "warnings": warnings,
    }
