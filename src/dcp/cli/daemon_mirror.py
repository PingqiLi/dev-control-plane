"""Shared local bare mirror maintenance and bounded packfile compaction for daemon repositories.

Design invariants:
- Pure Python standard library only.
- Uses per-repository `fcntl.flock` locks so concurrent daemon ticks never collide during `git gc`.
- Works for both standard checkouts (`<repo>/.git/objects/pack`) and bare mirrors (`<repo>/objects/pack`).
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
import fcntl
import os
from pathlib import Path
import shutil
import subprocess
import uuid
from typing import Any

DEFAULT_PACK_COMPACT_THRESHOLD = 20
_ALTERNATES_SHARED_MARKER = ".dcp-alternates-shared"
DAEMON_REPO_GROUPS: tuple[str, ...] = (
    "preland-repos",
    "review-repos",
    "compound-repos",
    "daemon-mirrors",
)


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _resolve_git_dir(repo_dir: Path) -> Path | None:
    if (repo_dir / ".git").is_dir():
        return repo_dir / ".git"
    if (repo_dir / "objects").is_dir() and (repo_dir / "HEAD").is_file():
        return repo_dir
    return None


def repo_gc_lock_path(repo_dir: Path) -> Path:
    """Return the unified per-repository flock path for sync, alternates, pre-land, and GC."""
    resolved = repo_dir.expanduser().resolve()
    git_dir = _resolve_git_dir(resolved)
    if git_dir is not None and git_dir != resolved:
        return git_dir / ".dcp-gc.lock"
    return resolved.parent / f".{resolved.name}.dcp-gc.lock"


@contextmanager
def _flock_file(lock_path: Path, flags: int):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as fh:
        fcntl.flock(fh.fileno(), flags)
        try:
            yield fh
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _is_shared_bare_mirror(git_dir: Path, resolved: Path) -> bool:
    """Return True when `git_dir` is a bare repository that may be referenced via Git alternates."""
    if git_dir != resolved:
        return False
    if resolved.parent.name == "daemon-mirrors":
        return True
    if (git_dir / _ALTERNATES_SHARED_MARKER).exists():
        return True
    mirror_objects = str((git_dir / "objects").resolve())
    state_root = resolved.parent.parent
    for group in DAEMON_REPO_GROUPS:
        if group == "daemon-mirrors":
            continue
        group_dir = state_root / group
        if not group_dir.is_dir():
            continue
        try:
            children = list(group_dir.iterdir())
        except OSError:
            continue
        for child in children:
            if child.is_symlink() or not child.is_dir():
                continue
            child_git = _resolve_git_dir(child)
            if child_git is None:
                continue
            alt_file = child_git / "objects" / "info" / "alternates"
            try:
                if alt_file.is_file() and mirror_objects in alt_file.read_text(encoding="utf-8").splitlines():
                    return True
            except OSError:
                continue
    return False


def count_packfiles(repo_dir: Path) -> int:
    """Count `.pack` files inside a standard or bare Git repository."""
    git_dir = _resolve_git_dir(repo_dir)
    if git_dir is None:
        return 0
    pack_dir = git_dir / "objects" / "pack"
    if not pack_dir.is_dir():
        return 0
    try:
        return sum(1 for entry in pack_dir.iterdir() if entry.name.endswith(".pack"))
    except OSError:
        return 0


def parse_pack_threshold(env_var: str = "DCP_PRELAND_GC_PACK_THRESHOLD", default: int = DEFAULT_PACK_COMPACT_THRESHOLD) -> int:
    raw = os.environ.get(env_var, "").strip().lower()
    if not raw:
        return default
    if raw in ("0", "false", "off", "no", "disabled"):
        return 0
    try:
        return max(0, int(raw))
    except ValueError:
        return default


def _run_compaction_commands(
    git_dir: Path,
    *,
    allow_prune: bool,
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    env = _git_env()
    base_cmd = ["git", "--git-dir", str(git_dir)]
    if allow_prune:
        subprocess.run(
            [*base_cmd, "worktree", "prune", "--expire=now"],
            capture_output=True,
            text=True,
            timeout=min(30.0, timeout),
            env=env,
            check=False,
        )
        return subprocess.run(
            [*base_cmd, "gc", "--prune=now", "--quiet"],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            check=False,
        )
    # Shared bare mirrors may have objects borrowed by satellites via objects/info/alternates:
    # never prune unreachable objects when compacting them.
    proc = subprocess.run(
        [*base_cmd, "repack", "-ad", "--keep-unreachable", "--quiet"],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        check=False,
    )
    if proc.returncode != 0 and "keep-unreachable" in (proc.stderr or ""):
        proc = subprocess.run(
            [*base_cmd, "repack", "-Ad", "--quiet"],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            check=False,
        )
    return proc


def compact_repo_if_needed(
    repo_dir: Path,
    *,
    pack_threshold: int = DEFAULT_PACK_COMPACT_THRESHOLD,
    force: bool = False,
    allow_prune: bool = True,
    timeout: float = 120.0,
    _lock_held: bool = False,
) -> dict[str, Any]:
    """Run lock-safe pack compaction (`git gc --prune=now` or prune-free repack for shared mirrors)."""
    resolved = repo_dir.expanduser().resolve()
    git_dir = _resolve_git_dir(resolved)
    if git_dir is None:
        return {"path": str(resolved), "status": "not_a_git_repo"}

    eff_allow_prune = bool(allow_prune) and not _is_shared_bare_mirror(git_dir, resolved)
    before = count_packfiles(resolved)
    if not force:
        if pack_threshold <= 0:
            return {"path": str(resolved), "status": "disabled", "packs_before": before}
        if before < pack_threshold:
            return {
                "path": str(resolved),
                "status": "skipped_below_threshold",
                "packs_before": before,
                "threshold": pack_threshold,
            }

    lock_path = repo_gc_lock_path(resolved)
    try:
        with ExitStack() as stack:
            if not _lock_held:
                try:
                    stack.enter_context(_flock_file(lock_path, fcntl.LOCK_EX | fcntl.LOCK_NB))
                except BlockingIOError:
                    return {"path": str(resolved), "status": "skipped_locked", "packs_before": before}
            gc = _run_compaction_commands(git_dir, allow_prune=eff_allow_prune, timeout=timeout)
            after = count_packfiles(resolved)
            if gc.returncode != 0:
                return {
                    "path": str(resolved),
                    "status": "failed",
                    "packs_before": before,
                    "packs_after": after,
                    "prune_allowed": eff_allow_prune,
                    "error": (gc.stderr or gc.stdout).strip()[:400],
                }
            return {
                "path": str(resolved),
                "status": "compacted",
                "packs_before": before,
                "packs_after": after,
                "prune_allowed": eff_allow_prune,
            }
    except (OSError, subprocess.SubprocessError) as exc:
        return {"path": str(resolved), "status": "failed", "packs_before": before, "error": str(exc)[:400]}


def _state_root(state_dir: Path | None = None) -> Path:
    if state_dir is not None:
        return state_dir.expanduser().resolve()
    env_state = os.environ.get("DCP_STATE_DIR", "").strip()
    if env_state:
        return Path(env_state).expanduser().resolve()
    return (Path.home() / ".local" / "state" / "dcp").resolve()


def shared_daemon_mirror_path(project_id: str, *, state_dir: Path | None = None) -> Path:
    from .workspace_guard import _safe_filename

    slug = _safe_filename(project_id)
    return _state_root(state_dir) / "daemon-mirrors" / f"{slug}.git"


def sync_shared_daemon_mirror(
    project_id: str,
    remote_url: str,
    *,
    branch: str = "main",
    state_dir: Path | None = None,
    pack_threshold: int = DEFAULT_PACK_COMPACT_THRESHOLD,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Create or fast-forward a shared bare mirror for local background daemons and compact on threshold."""
    mirror = shared_daemon_mirror_path(project_id, state_dir=state_dir)
    mirror.parent.mkdir(parents=True, exist_ok=True)
    lock_path = repo_gc_lock_path(mirror)
    env = _git_env()

    with _flock_file(lock_path, fcntl.LOCK_EX):
        created = False
        if not (mirror / "HEAD").is_file():
            tmp_dir = mirror.parent / f".{mirror.stem}.{uuid.uuid4().hex[:8]}.git"
            try:
                proc = subprocess.run(
                    ["git", "clone", "--bare", "--no-tags", "--branch", branch, "--single-branch", "--", remote_url, str(tmp_dir)],
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    env=env,
                    check=False,
                )
                if proc.returncode != 0:
                    raise RuntimeError((proc.stderr or proc.stdout).strip()[:400] or "git clone --bare failed")
                if mirror.exists():
                    shutil.rmtree(mirror)
                os.replace(tmp_dir, mirror)
                created = True
            except Exception:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                raise
        else:
            proc = subprocess.run(
                [
                    "git",
                    "--git-dir",
                    str(mirror),
                    "fetch",
                    "--no-tags",
                    "--quiet",
                    "--",
                    remote_url,
                    f"+refs/heads/{branch}:refs/heads/{branch}",
                ],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
                check=False,
            )
            if proc.returncode != 0:
                raise RuntimeError((proc.stderr or proc.stdout).strip()[:400] or "git fetch failed")
        compaction = compact_repo_if_needed(
            mirror,
            pack_threshold=pack_threshold,
            allow_prune=False,
            timeout=timeout,
            _lock_held=True,
        )
        return {
            "project_id": project_id,
            "mirror_path": str(mirror),
            "branch": branch,
            "created": created,
            "compaction": compaction,
        }


def attach_mirror_alternates(repo_dir: Path, bare_mirror: Path, *, repack_local: bool = False) -> bool:
    """Point a satellite daemon checkout's Git alternates at a shared bare mirror's objects directory."""
    resolved_repo = repo_dir.expanduser().resolve()
    resolved_mirror = bare_mirror.expanduser().resolve()
    git_dir = _resolve_git_dir(resolved_repo)
    mirror_objects = resolved_mirror / "objects"
    if git_dir is None or not mirror_objects.is_dir():
        return False
    if (git_dir / "objects").resolve() == mirror_objects.resolve():
        return False

    repo_lock = repo_gc_lock_path(resolved_repo)
    mirror_lock = repo_gc_lock_path(resolved_mirror)
    lock_specs = sorted(
        [(repo_lock, fcntl.LOCK_EX), (mirror_lock, fcntl.LOCK_SH)],
        key=lambda item: str(item[0]),
    )
    with ExitStack() as stack:
        seen: set[Path] = set()
        for path, flags in lock_specs:
            if path not in seen:
                stack.enter_context(_flock_file(path, flags))
                seen.add(path)
        try:
            (resolved_mirror / _ALTERNATES_SHARED_MARKER).open("a", encoding="utf-8").close()
        except OSError:
            pass
        alt_file = git_dir / "objects" / "info" / "alternates"
        alt_file.parent.mkdir(parents=True, exist_ok=True)
        target_line = str(mirror_objects)
        existing = alt_file.read_text(encoding="utf-8").splitlines() if alt_file.is_file() else []
        if target_line not in existing:
            existing.append(target_line)
            alt_file.write_text("\n".join(existing) + "\n", encoding="utf-8")
        if repack_local:
            subprocess.run(
                ["git", "--git-dir", str(git_dir), "repack", "-adl", "--quiet"],
                capture_output=True,
                text=True,
                timeout=120.0,
                env=_git_env(),
                check=False,
            )
            subprocess.run(
                ["git", "--git-dir", str(git_dir), "prune-packed", "--quiet"],
                capture_output=True,
                text=True,
                timeout=30.0,
                env=_git_env(),
                check=False,
            )
    return True


def compact_all_daemon_repos(
    *,
    state_dir: Path | None = None,
    pack_threshold: int = DEFAULT_PACK_COMPACT_THRESHOLD,
    force: bool = False,
) -> dict[str, Any]:
    """Scan local daemon repositories under `$DCP_STATE_DIR` and compact those above threshold."""
    root = _state_root(state_dir)
    repos: list[dict[str, Any]] = []
    for group in DAEMON_REPO_GROUPS:
        group_dir = root / group
        if not group_dir.is_dir():
            continue
        for child in sorted(group_dir.iterdir()):
            if child.is_symlink() or not child.is_dir() or child.name.startswith("."):
                continue
            if _resolve_git_dir(child) is None:
                continue
            result = compact_repo_if_needed(
                child,
                pack_threshold=pack_threshold,
                force=force,
                allow_prune=(group != "daemon-mirrors"),
            )
            repos.append({"group": group, "name": child.name, **result})
    compacted = sum(1 for r in repos if r.get("status") == "compacted")
    return {
        "state_dir": str(root),
        "pack_threshold": pack_threshold,
        "force": force,
        "scanned": len(repos),
        "compacted": compacted,
        "repos": repos,
    }


def register_mirror_gc_subcommand(subparsers: Any) -> None:
    """Register `dcp mirror gc` under `dcp mirror` without inflating `build_parser`."""
    m_gc = subparsers.add_parser(
        "gc",
        help="compact local daemon Git repositories and optionally sync a shared bare mirror",
    )
    m_gc.add_argument(
        "--pack-threshold",
        type=int,
        default=DEFAULT_PACK_COMPACT_THRESHOLD,
        help=f"compact when packfile count >= N (default: {DEFAULT_PACK_COMPACT_THRESHOLD})",
    )
    m_gc.add_argument("--force", action="store_true", help="compact regardless of packfile threshold")
    m_gc.add_argument("--state-dir", type=Path, default=None, help="override DCP_STATE_DIR")
    m_gc.add_argument("--sync-shared-project", default=None, help="project ID for shared bare mirror sync")
    m_gc.add_argument("--remote-url", default=None, help="remote URL for --sync-shared-project")
    m_gc.add_argument("--branch", default="main", help="branch for --sync-shared-project (default: main)")


def handle_mirror_gc_cli(args: Any, emit: Any) -> int:
    """Execute `dcp mirror gc`."""
    from ..core.errors import ValidationError

    shared_pid = getattr(args, "sync_shared_project", None)
    remote_url = getattr(args, "remote_url", None)
    state_dir = getattr(args, "state_dir", None)
    threshold = int(getattr(args, "pack_threshold", DEFAULT_PACK_COMPACT_THRESHOLD))
    if shared_pid:
        if not remote_url:
            raise ValidationError("--remote-url is required with --sync-shared-project")
        try:
            synced = sync_shared_daemon_mirror(
                shared_pid,
                remote_url,
                branch=str(getattr(args, "branch", "main") or "main"),
                state_dir=state_dir,
                pack_threshold=threshold,
            )
        except RuntimeError as exc:
            raise ValidationError(str(exc)) from exc
        emit(synced)
        return 0
    emit(
        compact_all_daemon_repos(
            state_dir=state_dir,
            pack_threshold=threshold,
            force=bool(getattr(args, "force", False)),
        )
    )
    return 0
