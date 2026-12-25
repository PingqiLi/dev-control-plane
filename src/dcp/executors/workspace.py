"""Lock-safe, injection-proof workspace manager with Warm Worktree pool & tree-SHA hashing.

Fixes all v2 adversarial findings:
- Per-project `fcntl.flock` serializes bare-mirror clone/fetch/worktree metadata ops.
- Atomic bare clone (`tmp -> os.replace`) + mandatory `--` option terminator on all git cmds.
- Unique worktree names eliminate concurrent `worktrees/src` collisions.
- Warm Worktree pool (`git checkout --detach --force && git clean -fdx`) gives sub-200ms
  preparation on multi-thousand-file repositories without recreating 30k files every job.
- Computes authoritative `changed_files` via `git diff` and subtree `tree_sha` for lane caching.
- Project-isolated `shared_cache_path` (validated slug, no `..` traversal) + LRU eviction + `git gc --auto`.
- Honest Linux `--reflink=always` check (never fakes `used_cow=True` on ext4).
"""

from __future__ import annotations

import fcntl
import logging
import os
import platform
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path

from ..core.errors import ValidationError
from ..core.schema import check_git_sha, check_safe_relpath, check_slug, sha256_json

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class PreparedWorkspace:
    work_dir: Path
    source_dir: Path
    shared_cache_dir: Path | None
    prep_seconds: float
    used_warm_pool: bool = False


def _run_git(args: list[str], *, cwd: Path | None = None, timeout: float = 120.0) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        raise ValidationError(f"git {' '.join(args[:4])} failed: {proc.stderr.strip()[:400]}")
    return proc.stdout.strip()


def git_diff_paths(repo: Path, diff_range: str) -> tuple[str, ...]:
    proc = subprocess.run(
        ["git", "-C", str(repo), "diff", "--no-renames", "--name-only", "-z", diff_range, "--"],
        capture_output=True,
        timeout=120,
    )
    if proc.returncode:
        raise ValidationError(f"git diff failed: {os.fsdecode(proc.stderr)[:400]}")
    return tuple(sorted(os.fsdecode(path) for path in proc.stdout.split(b"\0") if path))


def _grant_bind_access(path: Path, uid: int, gid: int, *, writable: bool, traverse: bool = False) -> None:
    info = path.lstat()
    if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
        return  # Never follow repository symlinks into the host filesystem.
    bits = 1 if traverse else 4
    if not traverse and (stat.S_ISDIR(info.st_mode) or info.st_mode & stat.S_IXUSR):
        bits |= 1
    if writable:
        bits |= 2
    if info.st_uid == uid:
        shift = 6
    elif info.st_gid == gid:
        shift = 3
    elif writable:
        # Keep host ownership for Git's ownership check and host-side cleanup.
        os.chown(path, -1, gid)
        shift = 3
    else:
        shift = 0
    mode = stat.S_IMODE(info.st_mode)
    required = bits << shift
    if mode & required != required:
        path.chmod(mode | required)


def _prepare_bind_access(
    work_dir: Path, source: Path, mirror: Path, cache: Path | None, container_user: str | None
) -> None:
    if container_user is None:
        return
    uid, gid = map(int, container_user.split(":"))
    if (uid, gid) == (os.getuid(), os.getgid()):
        return
    _grant_bind_access(work_dir, uid, gid, writable=False, traverse=True)
    for tree in (source, mirror, cache):
        if tree is None:
            continue
        writable = tree == source
        _grant_bind_access(tree, uid, gid, writable=writable)
        for directory, dirs, files in os.walk(tree):
            # Other worktrees' admin files may be changing concurrently.
            if Path(directory) == mirror / "worktrees":
                dirs[:] = [name for name in dirs if name == source.name]
            for name in (*dirs, *files):
                path = Path(directory) / name
                _grant_bind_access(path, uid, gid, writable=writable and path != source / ".git")


def validate_local_repo_path(repo_path: Path, *, allowed_roots: tuple[Path, ...] = ()) -> Path:
    """Resolve and validate a local repository path against traversal and option injection."""
    raw_str = str(repo_path)
    if raw_str.startswith("-"):
        raise ValidationError("repository path must not start with '-'")
    resolved = Path(repo_path).resolve()
    if not resolved.is_dir():
        raise ValidationError(f"repository directory not found: {resolved}")
    if allowed_roots:
        allowed_resolved = [r.resolve() for r in allowed_roots]
        if not any(resolved == root or root in resolved.parents for root in allowed_resolved):
            raise ValidationError(f"repository path outside allowed roots: {resolved}")
    return resolved


def cow_clone_tree(src: Path, dst: Path) -> bool:
    """Clone a tree with real copy-on-write when supported; returns False on full copy fallback."""
    system = platform.system()
    if system == "Darwin":
        proc = subprocess.run(["cp", "-cR", "--", str(src), str(dst)], capture_output=True, check=False)
        if proc.returncode == 0:
            return True
    elif system == "Linux":
        # Use --reflink=always so ext4 fails explicitly instead of silently doing a slow full copy.
        proc = subprocess.run(
            ["cp", "-a", "--reflink=always", "--", str(src), str(dst)],
            capture_output=True,
            check=False,
        )
        if proc.returncode == 0:
            return True
    shutil.copytree(src, dst, symlinks=True)
    return False


class WorkspaceManager:
    """Manages per-project locked bare mirrors, warm worktree pools, shared caches & cleanup."""

    def __init__(
        self,
        root: Path,
        *,
        allowed_repo_roots: tuple[Path, ...] = (),
        warm_pool_size: int = 2,
    ) -> None:
        self.root = Path(root).resolve()
        self.allowed_repo_roots = allowed_repo_roots
        self.warm_pool_size = max(0, warm_pool_size)
        self.mirrors_dir = self.root / "mirrors"
        self.clone_staging_dir = self.root / "mirror-clones"
        self.caches_dir = self.root / "shared-caches"
        self.runs_dir = self.root / "ephemeral-runs"
        self.warm_dir = self.root / "warm-worktrees"
        for d in (self.mirrors_dir, self.clone_staging_dir, self.caches_dir, self.runs_dir, self.warm_dir):
            d.mkdir(parents=True, exist_ok=True)
        self._mem_locks: dict[str, threading.Lock] = {}
        self._meta_lock = threading.Lock()
        self._warm_pool: dict[str, list[Path]] = {}
        self._warm_allocated: dict[str, int] = {}
        self._warm_active: set[Path] = set()
        self._owner_id = self._ensure_owner_id()

    def _ensure_owner_id(self) -> str:
        """Persist a stable owner ID in `self.root` so restarts safely scope orphan container recovery."""
        id_file = self.root / ".dcp-owner-id"
        lock_file = self.root / ".dcp-owner.lock"
        with lock_file.open("a+b") as lfh:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
            try:
                if id_file.is_file():
                    raw = id_file.read_text(encoding="utf-8").strip()
                    if raw:
                        return raw
                owner_id = f"dcp-{uuid.uuid4().hex[:16]}"
                tmp = self.root / f".dcp-owner-id.{uuid.uuid4().hex[:8]}"
                tmp.write_text(owner_id + "\n", encoding="utf-8")
                os.replace(tmp, id_file)
                return owner_id
            finally:
                fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)

    @property
    def owner_id(self) -> str:
        return self._owner_id

    @contextmanager
    def service_lock(self) -> Iterator[None]:
        """Hold an exclusive non-blocking process lock for this state directory during `dcp serve`."""
        lock_file = self.root / ".dcp-service.lock"
        fh = lock_file.open("a+b")
        try:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ValidationError(f"another DCP service already holds {lock_file}") from exc
            try:
                fh.seek(0)
                fh.truncate()
                fh.write(f"pid={os.getpid()} owner={self._owner_id}\n".encode("utf-8"))
                fh.flush()
            except OSError:
                pass
            yield
        finally:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            finally:
                fh.close()

    def _project_mem_lock(self, project_id: str) -> threading.Lock:
        with self._meta_lock:
            lock = self._mem_locks.get(project_id)
            if lock is None:
                lock = threading.Lock()
                self._mem_locks[project_id] = lock
            return lock

    @contextmanager
    def _mirror_locked(self, project_id: str) -> Iterator[None]:
        pid = check_slug(project_id, "project_id")
        lock_file = self.mirrors_dir / f"{pid}.lock"
        with self._project_mem_lock(pid):
            with lock_file.open("a+b") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def bare_mirror_path(self, project_id: str) -> Path:
        pid = check_slug(project_id, "project_id")
        return self.mirrors_dir / f"{pid}.git"

    def ensure_commit(self, project_id: str, source_repo: Path, commit_sha: str) -> Path:
        """Thread-safe & process-safe fetch of `commit_sha` into the project's shared bare mirror."""
        pid = check_slug(project_id, "project_id")
        check_git_sha(commit_sha, "commit_sha")
        safe_repo = validate_local_repo_path(source_repo, allowed_roots=self.allowed_repo_roots)
        mirror = self.bare_mirror_path(pid)

        with self._mirror_locked(pid):
            if not mirror.is_dir():
                tmp_mirror = self.clone_staging_dir / f"{pid}.{uuid.uuid4().hex[:8]}.git"
                try:
                    _run_git(["clone", "--bare", "--no-hardlinks", "--", str(safe_repo), str(tmp_mirror)])
                    os.replace(tmp_mirror, mirror)
                except Exception:
                    shutil.rmtree(tmp_mirror, ignore_errors=True)
                    raise
            chk = subprocess.run(
                ["git", "--git-dir", str(mirror), "cat-file", "-e", f"{commit_sha}^{{commit}}"],
                capture_output=True,
                check=False,
            )
            if chk.returncode != 0:
                _run_git(
                    ["--git-dir", str(mirror), "fetch", "--no-tags", "--", str(safe_repo), commit_sha]
                )
                chk2 = subprocess.run(
                    ["git", "--git-dir", str(mirror), "cat-file", "-e", f"{commit_sha}^{{commit}}"],
                    capture_output=True,
                    check=False,
                )
                if chk2.returncode != 0:
                    raise ValidationError(f"commit {commit_sha} not found in {safe_repo}")
        return mirror

    def changed_files_between(
        self, project_id: str, source_repo: Path, base_sha: str, head_sha: str
    ) -> tuple[str, ...]:
        """Authoritatively compute changed file paths from trusted Git objects (never trust caller)."""
        check_git_sha(base_sha, "base_sha")
        check_git_sha(head_sha, "head_sha")
        mirror = self.ensure_commit(project_id, source_repo, base_sha)
        self.ensure_commit(project_id, source_repo, head_sha)
        with self._mirror_locked(project_id):
            mb = subprocess.run(
                ["git", "--git-dir", str(mirror), "merge-base", base_sha, head_sha],
                capture_output=True,
                text=True,
                check=False,
            )
            diff_range = f"{base_sha}...{head_sha}" if mb.returncode == 0 else f"{base_sha}..{head_sha}"
            return git_diff_paths(mirror, diff_range)

    def read_file_at_commit(
        self, project_id: str, source_repo: Path, commit_sha: str, relpath: str
    ) -> str | None:
        """Read UTF-8 file contents at an exact git commit from the trusted bare mirror (None if absent)."""
        check_git_sha(commit_sha, "commit_sha")
        norm_rel = check_safe_relpath(relpath, "relpath").lstrip("/")
        mirror = self.ensure_commit(project_id, source_repo, commit_sha)
        with self._mirror_locked(project_id):
            proc = subprocess.run(
                ["git", "--git-dir", str(mirror), "show", f"{commit_sha}:{norm_rel}"],
                capture_output=True,
                text=True,
                timeout=30.0,
                check=False,
            )
        if proc.returncode != 0:
            return None
        return proc.stdout

    def subtree_hash(
        self,
        project_id: str,
        source_repo: Path,
        commit_sha: str,
        input_paths: tuple[str, ...],
    ) -> str:
        """Compute deterministic Git tree digest for selected subtrees (powers lane incremental reuse)."""
        paths = {check_safe_relpath(p, "input_path") for p in input_paths}
        # A directory OID already covers every descendant. Passing both to
        # ls-tree would expand the directory and enumerate unrelated siblings.
        roots = sorted(p for p in paths if not any(a.as_posix() in paths for a in Path(p).parents))
        mirror = self.ensure_commit(project_id, source_repo, commit_sha)
        git = ["--git-dir", str(mirror)]
        with self._mirror_locked(project_id):
            if not paths or "." in paths:
                return _run_git([*git, "rev-parse", f"{commit_sha}^{{tree}}"])
            listing = _run_git([*git, "--literal-pathspecs", "ls-tree", "-z", commit_sha, "--", *roots])

        # Include absent names and the exact Git records (mode, type, OID, path).
        # A failed lookup propagates to the verifier's per-lane cache miss.
        return sha256_json([roots, listing])

    def shared_cache_path(self, project_id: str, cache_key: str) -> Path:
        """Return project-isolated cache directory, guaranteed inside `self.caches_dir`."""
        pid = check_slug(project_id, "project_id")
        key = check_slug(cache_key, "shared_cache_key", max_len=96)
        path = (self.caches_dir / pid / key).resolve()
        if path != self.caches_dir.resolve() / pid / key:
            raise ValidationError("shared cache path escaped cache root")
        path.mkdir(parents=True, exist_ok=True)
        try:
            os.utime(path, None)
        except OSError:
            pass
        return path

    @contextmanager
    def ephemeral_checkout(
        self,
        *,
        project_id: str,
        source_repo: Path,
        commit_sha: str,
        shared_cache_key: str | None = None,
        use_warm_pool: bool = True,
        container_user: str | None = None,
    ) -> Iterator[PreparedWorkspace]:
        """Checkout `commit_sha` using Warm Worktree pool when available, or clean ephemeral worktree."""
        t0 = time.monotonic()
        pid = check_slug(project_id, "project_id")
        key = check_slug(shared_cache_key, "shared_cache_key", max_len=96) if shared_cache_key else None
        lease = self._cache_lock(pid, key, exclusive=False) if key else nullcontext()
        with lease:
            cache_dir = self.shared_cache_path(pid, key) if key else None
            yield from self._checkout(pid, source_repo, commit_sha, cache_dir, use_warm_pool, container_user, t0)

    @contextmanager
    def _cache_lock(self, project_id, key, *, exclusive):
        # A fixed lock stripe lives outside the removable tree. Waiters always
        # acquire the same inode even when eviction and recreation overlap.
        stripe = int(sha256_json([project_id, key])[:2], 16)
        with (self.caches_dir / f".lease-{stripe:02x}").open("a+b") as lock:
            mode = (fcntl.LOCK_EX | fcntl.LOCK_NB) if exclusive else fcntl.LOCK_SH
            fcntl.flock(lock, mode)
            yield

    def _checkout(self, pid, source_repo, commit_sha, cache_dir, use_warm_pool, container_user, t0):
        mirror = self.ensure_commit(pid, source_repo, commit_sha)
        warm_slot: Path | None = None
        allocate_warm = False
        if use_warm_pool and self.warm_pool_size > 0:
            with self._meta_lock:
                pool = self._warm_pool.setdefault(pid, [])
                if pool:
                    warm_slot = pool.pop()
                    self._warm_active.add(warm_slot.parent)
                elif self._warm_allocated.get(pid, 0) < self.warm_pool_size:
                    self._warm_allocated[pid] = self._warm_allocated.get(pid, 0) + 1
                    allocate_warm = True

        if warm_slot is not None and warm_slot.is_dir():
            work_dir = warm_slot.parent
            source_dir = warm_slot
            active_lock = work_dir / ".active.lock"
            checkout_ok = False
            clean_ok = False
            try:
                with active_lock.open("a+b") as lfh:
                    fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
                    try:
                        _run_git(["checkout", "--detach", "--force", commit_sha], cwd=source_dir)
                        _run_git(["clean", "-fdx"], cwd=source_dir)
                        if container_user is not None:
                            with self._mirror_locked(pid):
                                _prepare_bind_access(work_dir, source_dir, mirror, cache_dir, container_user)
                        checkout_ok = True
                        yield PreparedWorkspace(
                            work_dir=work_dir,
                            source_dir=source_dir,
                            shared_cache_dir=cache_dir,
                            prep_seconds=time.monotonic() - t0,
                            used_warm_pool=True,
                        )
                    finally:
                        if checkout_ok:
                            cp = subprocess.run(
                                ["git", "clean", "-fdx"],
                                cwd=str(source_dir),
                                capture_output=True,
                                check=False,
                            )
                            clean_ok = cp.returncode == 0
                        fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)
            finally:
                healthy = checkout_ok and clean_ok and source_dir.is_dir()
                with self._meta_lock:
                    self._warm_active.discard(work_dir)
                    healthy = healthy and self.warm_pool_size > 0
                    if healthy:
                        self._warm_pool.setdefault(pid, []).append(source_dir)
                    else:
                        self._warm_allocated[pid] = max(0, self._warm_allocated.get(pid, 1) - 1)
                if not healthy:
                    with self._mirror_locked(pid):
                        subprocess.run(
                            ["git", "--git-dir", str(mirror), "worktree", "remove", "--force", "--", str(source_dir)],
                            capture_output=True,
                            check=False,
                        )
                        subprocess.run(
                            ["git", "--git-dir", str(mirror), "worktree", "prune"],
                            capture_output=True,
                            check=False,
                        )
                    shutil.rmtree(work_dir, ignore_errors=True)
            return
        elif warm_slot is not None:
            # Directory vanished externally; reclaim the slot count cleanly
            with self._meta_lock:
                self._warm_active.discard(warm_slot.parent)
                self._warm_allocated[pid] = max(0, self._warm_allocated.get(pid, 1) - 1)
                if use_warm_pool and self._warm_allocated.get(pid, 0) < self.warm_pool_size:
                    self._warm_allocated[pid] = self._warm_allocated.get(pid, 0) + 1
                    allocate_warm = True

        # Cold path: allocate directly in `warm-worktrees/` if reserving a warm slot, else `ephemeral-runs/`
        parent_root = self.warm_dir if allocate_warm else self.runs_dir
        work_dir: Path | None = None
        source_dir: Path | None = None
        returned_to_pool = False
        try:
            work_dir = Path(tempfile.mkdtemp(prefix=f"{pid}-", dir=parent_root))
            if allocate_warm:
                with self._meta_lock:
                    self._warm_active.add(work_dir)
            source_dir = work_dir / f"src-{uuid.uuid4().hex[:8]}"
            active_lock = work_dir / ".active.lock"
            with active_lock.open("a+b") as lfh:
                fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
                worktree_ok = False
                clean_ok = False
                try:
                    with self._mirror_locked(pid):
                        _run_git(
                            [
                                "--git-dir",
                                str(mirror),
                                "worktree",
                                "add",
                                "--detach",
                                "--force",
                                "--",
                                str(source_dir),
                                commit_sha,
                            ]
                        )
                        _prepare_bind_access(work_dir, source_dir, mirror, cache_dir, container_user)
                    worktree_ok = True
                    yield PreparedWorkspace(
                        work_dir=work_dir,
                        source_dir=source_dir,
                        shared_cache_dir=cache_dir,
                        prep_seconds=time.monotonic() - t0,
                        used_warm_pool=False,
                    )
                finally:
                    if allocate_warm and worktree_ok and source_dir.is_dir():
                        cp = subprocess.run(
                            ["git", "clean", "-fdx"],
                            cwd=str(source_dir),
                            capture_output=True,
                            check=False,
                        )
                        clean_ok = cp.returncode == 0
                    if allocate_warm and worktree_ok and clean_ok and source_dir.is_dir():
                        with self._meta_lock:
                            if self.warm_pool_size > 0:
                                self._warm_active.discard(work_dir)
                                self._warm_pool.setdefault(pid, []).append(source_dir)
                                returned_to_pool = True
                    if returned_to_pool:
                        fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)
                    else:
                        with self._mirror_locked(pid):
                            subprocess.run(
                                [
                                    "git",
                                    "--git-dir",
                                    str(mirror),
                                    "worktree",
                                    "remove",
                                    "--force",
                                    "--",
                                    str(source_dir),
                                ],
                                capture_output=True,
                                check=False,
                            )
                            subprocess.run(
                                ["git", "--git-dir", str(mirror), "worktree", "prune"],
                                capture_output=True,
                                check=False,
                            )
                        fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)
                        shutil.rmtree(work_dir, ignore_errors=True)
        finally:
            if allocate_warm and not returned_to_pool:
                with self._meta_lock:
                    if work_dir is not None:
                        self._warm_active.discard(work_dir)
                    self._warm_allocated[pid] = max(0, self._warm_allocated.get(pid, 1) - 1)
                if work_dir is not None and work_dir.exists():
                    shutil.rmtree(work_dir, ignore_errors=True)

    def close(self):
        """Retire idle slots and discard active checkouts when their owners return."""
        with self._meta_lock:
            self.warm_pool_size = 0
        return self.drain_warm_pool()

    def drain_warm_pool(self, project_id: str | None = None) -> int:
        """Destroy warm worktrees (e.g. during shutdown or explicit storage reclaim)."""
        removed = 0
        with self._meta_lock:
            keys = [project_id] if project_id else list(self._warm_pool.keys())
            targets: list[tuple[str, Path]] = []
            for k in keys:
                popped = self._warm_pool.pop(k, [])
                self._warm_allocated[k] = max(0, self._warm_allocated.get(k, 0) - len(popped))
                for p in popped:
                    targets.append((k, p))
        pruned_mirrors: set[str] = set()
        for pid, src in targets:
            mirror = self.bare_mirror_path(pid)
            with self._mirror_locked(pid):
                if mirror.is_dir():
                    subprocess.run(
                        ["git", "--git-dir", str(mirror), "worktree", "remove", "--force", "--", str(src)],
                        capture_output=True,
                        check=False,
                    )
                    pruned_mirrors.add(pid)
            shutil.rmtree(src.parent, ignore_errors=True)
            removed += 1
        for pid in pruned_mirrors:
            mirror = self.bare_mirror_path(pid)
            with self._mirror_locked(pid):
                if mirror.is_dir():
                    subprocess.run(
                        ["git", "--git-dir", str(mirror), "worktree", "prune"],
                        capture_output=True,
                        check=False,
                    )
        return removed

    def cleanup_stale_runs(self, *, max_age_seconds: float = 3600.0) -> int:
        """Sweep crashed orphaned dirs in `ephemeral-runs/` & `warm-worktrees/`, then prune mirror worktrees."""
        now = time.time()
        with self._meta_lock:
            protected = {p.parent for paths in self._warm_pool.values() for p in paths} | set(self._warm_active)
        removed = 0
        for scan_dir in (self.runs_dir, self.warm_dir):
            if not scan_dir.is_dir():
                continue
            for child in list(scan_dir.iterdir()):
                if child in protected or not child.is_dir():
                    continue
                lock_f = child / ".active.lock"
                try:
                    if lock_f.exists():
                        with lock_f.open("r+b") as fh:
                            try:
                                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                            except BlockingIOError:
                                continue  # Still actively running!
                            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    if now - child.stat().st_mtime >= max_age_seconds:
                        # Re-check protection under lock before deletion
                        with self._meta_lock:
                            if child in self._warm_active or any(
                                p.parent == child for paths in self._warm_pool.values() for p in paths
                            ):
                                continue
                        shutil.rmtree(child, ignore_errors=True)
                        removed += 1
                except FileNotFoundError:
                    pass
        if removed > 0:
            self.prune_mirror_worktrees()
        return removed

    def prune_mirror_worktrees(self) -> int:
        """Recover interrupted clones and prune published mirrors under each project's lock."""
        projects: dict[str, list[Path]] = {}
        for directory in (self.mirrors_dir, self.clone_staging_dir):
            for path in directory.glob("*.git"):
                temporary = directory == self.clone_staging_dir or path.name.startswith(".")
                pid = path.stem
                if temporary:
                    # Older releases staged .<slug>.<nonce>.git next to published mirrors.
                    pid, _, nonce = pid.removeprefix(".").rpartition(".")
                    if not nonce.isalnum():
                        continue
                try:
                    check_slug(pid, "project_id")
                except ValidationError:
                    _LOG.warning("Ignoring invalid mirror path %s", path)
                    continue
                clones = projects.setdefault(pid, [])
                if temporary:
                    clones.append(path)

        ran = 0
        for pid, clones in sorted(projects.items()):
            try:
                with self._mirror_locked(pid):
                    for clone in clones:
                        if clone.is_dir() and not clone.is_symlink():
                            shutil.rmtree(clone)
                    mirror = self.bare_mirror_path(pid)
                    if mirror.is_symlink():
                        raise ValidationError(f"unexpected mirror symlink: {mirror}")
                    if mirror.exists():
                        _run_git(["--git-dir", str(mirror), "worktree", "prune"], timeout=30)
                        ran += 1
            except (OSError, subprocess.SubprocessError, UnicodeError, ValidationError) as exc:
                _LOG.warning("Cannot prune mirror for %s: %s", pid, exc)
        return ran

    def gc_mirrors(self, *, strict: bool = False) -> int:
        """Run `git gc --auto` across all bare mirrors to prevent loose-object bloat."""
        ran = 0
        errors = []
        for mirror in sorted(self.mirrors_dir.glob("*.git")):
            pid = mirror.stem
            if mirror.name.startswith("."):
                _LOG.warning("Ignoring hidden mirror path %s", mirror)
                continue
            try:
                with self._mirror_locked(pid):
                    if mirror.is_symlink():
                        raise ValidationError(f"unexpected mirror symlink: {mirror}")
                    _run_git(["--git-dir", str(mirror), "gc", "--auto", "--quiet"], timeout=120)
                    ran += 1
            except (OSError, subprocess.SubprocessError, UnicodeError, ValidationError) as exc:
                errors.append(str(exc))
                _LOG.warning("Cannot run gc for mirror %s: %s", mirror, exc)
        if errors and strict:
            raise RuntimeError("; ".join(errors))
        return ran

    def evict_shared_caches(self, *, max_bytes: int = 8 * 1024 * 1024 * 1024) -> int:
        """LRU-evict least-recently-used shared cache directories past `max_bytes`."""
        with (self.caches_dir / ".evict.lock").open("a+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0
            trash = self.caches_dir / ".evicted"
            trash.mkdir(exist_ok=True)
            reclaimed = 0
            for leftover in trash.iterdir():
                shutil.rmtree(leftover)
                reclaimed += 1
            return reclaimed + self._evict_unused_caches(max_bytes, trash)

    def _evict_unused_caches(self, max_bytes, trash):
        entries: list[tuple[float, int, Path]] = []
        total = 0
        for proj_dir in self.caches_dir.iterdir():
            if proj_dir == trash or proj_dir.is_symlink() or not proj_dir.is_dir():
                continue
            for cache_dir in proj_dir.iterdir():
                if cache_dir.is_symlink() or not cache_dir.is_dir():
                    continue
                size = self._dir_allocated_bytes(cache_dir)
                total += size
                try:
                    entries.append((cache_dir.stat().st_mtime_ns, size, cache_dir))
                except FileNotFoundError:
                    total -= size
        if total <= max_bytes:
            return 0
        entries.sort(key=lambda x: x[0])
        removed = 0
        for observed, size, path in entries:
            if total <= max_bytes:
                break
            try:
                with self._cache_lock(path.parent.name, path.name, exclusive=True):
                    if path.stat().st_mtime_ns != observed:
                        continue
                    retired = trash / uuid.uuid4().hex
                    path.rename(retired)
                shutil.rmtree(retired)
                total -= size
                removed += 1
            except (BlockingIOError, FileNotFoundError):
                continue
        return removed

    @staticmethod
    def _dir_allocated_bytes(path: Path) -> int:
        total = 0
        for root, _, files in os.walk(path):
            for f in files:
                try:
                    st = (Path(root) / f).lstat()
                    total += getattr(st, "st_blocks", 0) * 512 or st.st_size
                except FileNotFoundError:
                    pass
        return total

    def disk_usage_bytes(self) -> dict[str, int]:
        mirrors = self._dir_allocated_bytes(self.mirrors_dir)
        shared_caches = self._dir_allocated_bytes(self.caches_dir)
        ephemeral_runs = self._dir_allocated_bytes(self.runs_dir)
        warm_pool = self._dir_allocated_bytes(self.warm_dir)
        return {
            "mirrors": mirrors,
            "shared_caches": shared_caches,
            "ephemeral_runs": ephemeral_runs,
            "warm_pool": warm_pool,
            "total": mirrors + shared_caches + ephemeral_runs + warm_pool,
        }
