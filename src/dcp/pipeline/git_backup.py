"""Project-agnostic one-way Git backup sync from canonical bare repo to remote mirror.

Security & reliability invariants:
- Strictly non-force fast-forward pushes only (`git push --no-tags -- <remote> refs/heads/<b>:refs/heads/<rb>`).
- Never embeds secrets in URLs, argv, logs, or persisted status; uses an ephemeral secret-free
  `GIT_ASKPASS` helper reading credentials exclusively from subprocess environment variables.
- Serialized with a dedicated per-branch backup flock independent of `branch_merge_lock` so slow
  or failing remote network calls never block local `dcp land` merges.
- Persists durable sync telemetry in SQLite KV (`namespace="git_backup", key="status"`).
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
import os
import re
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ..core.db import StateDB
from ..core.projects import ProjectSpec, resolve_git_backup_config
from .merge import _extract_project_repo_targets

_LOG = logging.getLogger(__name__)

GIT_BACKUP_KV_NAMESPACE = "git_backup"
GIT_BACKUP_KV_KEY = "status"

_BACKUP_LOCKS_GUARD = threading.Lock()
_BACKUP_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_URL_CRED_RE = re.compile(r"(https?://)([^/\s@]+)@", re.IGNORECASE)


@dataclass(frozen=True)
class GitBackupResult:
    ok: bool
    status: str
    project_id: str
    branch: str
    remote_branch: str
    remote_url: str | None
    local_head_sha: str | None
    pushed_sha: str | None
    remote_head_sha: str | None
    duration_ms: int
    error: str | None
    synced_at: float
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "project_id": self.project_id,
            "branch": self.branch,
            "remote_branch": self.remote_branch,
            "remote_url": self.remote_url,
            "local_head_sha": self.local_head_sha,
            "pushed_sha": self.pushed_sha,
            "remote_head_sha": self.remote_head_sha,
            "duration_ms": self.duration_ms,
            "error": self.error,
            "synced_at": self.synced_at,
            "reason": self.reason,
        }


@contextlib.contextmanager
def _git_backup_lock(project_id: str, branch: str, repo_path: Path | None) -> Iterator[None]:
    """Process + cross-process flock independent of `branch_merge_lock`."""
    key = (project_id, branch)
    with _BACKUP_LOCKS_GUARD:
        lock = _BACKUP_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _BACKUP_LOCKS[key] = lock
    with lock:
        lock_fh = None
        try:
            if repo_path is not None and repo_path.is_dir():
                lock_dir = repo_path / ".git" if (repo_path / ".git").is_dir() else repo_path
                safe_br = re.sub(r"[^A-Za-z0-9_.-]+", "_", branch)[:80] or "main"
                lock_file = lock_dir / f".dcp-git-backup-{safe_br}.lock"
                lock_fh = lock_file.open("a+b")
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            if lock_fh is not None:
                try:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                finally:
                    lock_fh.close()


def _redact_secret(text: str, secret: str | None = None) -> str:
    cleaned = str(text or "")
    if secret:
        cleaned = cleaned.replace(secret, "<REDACTED>")
        encoded = quote(secret, safe="")
        if encoded and encoded != secret:
            cleaned = cleaned.replace(encoded, "<REDACTED>")
    cleaned = _URL_CRED_RE.sub(r"\1<REDACTED>@", cleaned)
    return cleaned.strip()[:400]


def _resolve_canonical_repo(spec: ProjectSpec, repo_path: Path | None = None) -> Path | None:
    if repo_path is not None:
        return Path(repo_path)
    for candidate, _branch in _extract_project_repo_targets(spec):
        if candidate.is_dir():
            return candidate
    return None


def _read_local_branch_head(repo: Path, branch: str) -> str | None:
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", f"refs/heads/{branch}"],
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip()
    return sha or None


def resolve_backup_remote_url(spec: ProjectSpec, cfg: dict[str, Any] | None = None) -> str | None:
    resolved = cfg if cfg is not None else resolve_git_backup_config(spec)
    url = str(resolved.get("remote_url") or "").strip()
    return url or None


@contextlib.contextmanager
def _git_auth_env(
    remote_url: str,
    *,
    token: str | None,
    username: str,
) -> Iterator[dict[str, str]]:
    """Build non-interactive Git subprocess env using a secret-free ephemeral GIT_ASKPASS script."""
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    if remote_url.startswith("ssh://") or ("://" not in remote_url and "@" in remote_url and ":" in remote_url):
        env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes -o ConnectTimeout=15")

    if not token or not remote_url.startswith(("https://", "http://")):
        yield env
        return

    with tempfile.TemporaryDirectory(prefix="dcp-git-askpass-") as tmpdir:
        os.chmod(tmpdir, 0o700)
        script_path = Path(tmpdir) / "askpass.sh"
        script_path.write_text(
            "#!/bin/sh\n"
            "case \"$1\" in\n"
            "  *Username*|*username*) printf '%s\\n' \"$DCP_GIT_ASKPASS_USERNAME\" ;;\n"
            "  *) printf '%s\\n' \"$DCP_GIT_ASKPASS_PASSWORD\" ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        os.chmod(script_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
        env["GIT_ASKPASS"] = str(script_path)
        env["DCP_GIT_ASKPASS_USERNAME"] = username
        env["DCP_GIT_ASKPASS_PASSWORD"] = token
        yield env


def _classify_push_failure(stderr: str) -> str:
    low = stderr.lower()
    if any(
        marker in low
        for marker in (
            "non-fast-forward",
            "fetch first",
            "updates were rejected",
            "[rejected]",
            "cannot lock ref",
        )
    ):
        return "non_fast_forward"
    if any(
        marker in low
        for marker in (
            "authentication failed",
            "could not read username",
            "could not read password",
            "permission denied",
            "access denied",
            "403",
            "401",
            "repository not found",
        )
    ):
        return "auth_failed"
    return "push_failed"


def _ls_remote_branch_sha(
    repo: Path,
    remote_url: str,
    remote_branch: str,
    *,
    env: dict[str, str],
    timeout: float,
) -> tuple[bool, str | None, str]:
    target_ref = f"refs/heads/{remote_branch}"
    proc = subprocess.run(
        ["git", "-C", str(repo), "ls-remote", "--heads", "--", remote_url, target_ref],
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        return False, None, proc.stderr or proc.stdout
    for line in proc.stdout.splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2 and parts[1].strip() == target_ref:
            sha = parts[0].strip()
            if sha:
                return True, sha, ""
    return True, None, ""


def load_git_backup_status(db: StateDB | None, project_id: str) -> dict[str, Any]:
    if db is None:
        return {}
    rec = db.kv_get(project_id, GIT_BACKUP_KV_NAMESPACE, GIT_BACKUP_KV_KEY)
    if rec is None or not isinstance(rec[1], dict):
        return {}
    return dict(rec[1])


def record_git_backup_status(
    db: StateDB | None,
    spec: ProjectSpec,
    result: GitBackupResult,
) -> dict[str, Any]:
    cfg = resolve_git_backup_config(spec)
    prev = load_git_backup_status(db, spec.project_id)
    same_target = (
        prev.get("remote_url") == result.remote_url
        and prev.get("remote_branch") == result.remote_branch
    )
    prev_pushed = (
        prev.get("last_pushed_sha")
        if same_target and isinstance(prev.get("last_pushed_sha"), str)
        else None
    )
    prev_remote_head = prev.get("remote_head_sha") if same_target else None
    prev_success_at = (
        prev.get("last_success_at")
        if same_target and isinstance(prev.get("last_success_at"), (int, float))
        else None
    )
    prev_failures = int(prev.get("consecutive_failures") or 0) if same_target else 0

    if result.ok:
        last_pushed_sha = result.pushed_sha or prev_pushed
        last_success_at: float | None = result.synced_at
        consecutive_failures = 0
        last_error = None
    else:
        last_pushed_sha = prev_pushed
        last_success_at = float(prev_success_at) if prev_success_at is not None else None
        consecutive_failures = prev_failures + 1
        last_error = result.error

    in_sync = bool(
        result.ok
        and result.local_head_sha
        and last_pushed_sha == result.local_head_sha
    )
    payload: dict[str, Any] = {
        "enabled": cfg["enabled"],
        "remote_url": result.remote_url,
        "branch": result.branch,
        "remote_branch": result.remote_branch,
        "push_on_land": cfg["push_on_land"],
        "interval_seconds": cfg["interval_seconds"],
        "retry_backoff_seconds": cfg["retry_backoff_seconds"],
        "local_head_sha": result.local_head_sha,
        "last_pushed_sha": last_pushed_sha,
        "remote_head_sha": result.remote_head_sha if result.remote_head_sha is not None else prev_remote_head,
        "in_sync": in_sync,
        "last_status": result.status,
        "last_reason": result.reason,
        "last_attempt_at": result.synced_at,
        "last_success_at": last_success_at,
        "last_duration_ms": result.duration_ms,
        "consecutive_failures": consecutive_failures,
        "last_error": last_error,
    }
    if db is not None:
        try:
            db.kv_cas_put(spec.project_id, GIT_BACKUP_KV_NAMESPACE, GIT_BACKUP_KV_KEY, payload, now=result.synced_at)
        except Exception:
            _LOG.warning("failed to persist git_backup status for %s", spec.project_id, exc_info=True)
    return payload


def get_git_backup_status(
    db: StateDB | None,
    spec: ProjectSpec,
    *,
    repo_path: Path | None = None,
) -> dict[str, Any]:
    """Return live git_backup status view combining persisted state and live canonical HEAD."""
    cfg = resolve_git_backup_config(spec)
    saved = load_git_backup_status(db, spec.project_id)
    repo = _resolve_canonical_repo(spec, repo_path=repo_path)
    live_head = _read_local_branch_head(repo, cfg["branch"]) if repo is not None else None
    last_pushed = saved.get("last_pushed_sha") if isinstance(saved.get("last_pushed_sha"), str) else None
    same_target = (
        saved.get("remote_url") == cfg["remote_url"]
        and saved.get("remote_branch") == cfg["remote_branch"]
    )
    in_sync = bool(
        live_head
        and last_pushed
        and same_target
        and last_pushed == live_head
        and int(saved.get("consecutive_failures") or 0) == 0
    )
    return {
        "enabled": cfg["enabled"],
        "remote_url": cfg["remote_url"],
        "branch": cfg["branch"],
        "remote_branch": cfg["remote_branch"],
        "token_env": cfg["token_env"],
        "push_on_land": cfg["push_on_land"],
        "interval_seconds": cfg["interval_seconds"],
        "retry_backoff_seconds": cfg["retry_backoff_seconds"],
        "local_head_sha": live_head,
        "last_pushed_sha": last_pushed if same_target else None,
        "remote_head_sha": saved.get("remote_head_sha") if same_target else None,
        "in_sync": in_sync,
        "last_status": saved.get("last_status"),
        "last_reason": saved.get("last_reason"),
        "last_attempt_at": saved.get("last_attempt_at"),
        "last_success_at": saved.get("last_success_at"),
        "last_duration_ms": saved.get("last_duration_ms"),
        "consecutive_failures": int(saved.get("consecutive_failures") or 0),
        "last_error": saved.get("last_error"),
    }


def sync_project_git_backup(
    db: StateDB | None,
    spec: ProjectSpec,
    *,
    repo_path: Path | None = None,
    force_check: bool = False,
    allow_disabled: bool = False,
    reason: str = "periodic",
) -> GitBackupResult:
    """Push canonical `refs/heads/<branch>` non-force to configured remote mirror and persist status."""
    started = time.monotonic()
    now_ts = time.time()
    cfg = resolve_git_backup_config(spec)
    branch = cfg["branch"]
    remote_branch = cfg["remote_branch"]
    remote_url = resolve_backup_remote_url(spec, cfg)

    def _finish(
        *,
        ok: bool,
        status: str,
        local_head_sha: str | None = None,
        pushed_sha: str | None = None,
        remote_head_sha: str | None = None,
        error: str | None = None,
        persist: bool = True,
    ) -> GitBackupResult:
        res = GitBackupResult(
            ok=ok,
            status=status,
            project_id=spec.project_id,
            branch=branch,
            remote_branch=remote_branch,
            remote_url=remote_url,
            local_head_sha=local_head_sha,
            pushed_sha=pushed_sha,
            remote_head_sha=remote_head_sha,
            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            error=error,
            synced_at=time.time() if persist else now_ts,
            reason=reason,
        )
        if persist:
            record_git_backup_status(db, spec, res)
        return res

    if not cfg["enabled"] and not allow_disabled:
        return _finish(ok=True, status="skipped_disabled", persist=False)

    if not remote_url:
        return _finish(
            ok=False,
            status="not_configured",
            error="git_backup.remote_url is not configured and could not be derived",
        )

    repo = _resolve_canonical_repo(spec, repo_path=repo_path)
    if repo is None or not repo.is_dir():
        return _finish(
            ok=False,
            status="not_configured",
            error="canonical repository path is not configured or unavailable",
        )

    with _git_backup_lock(spec.project_id, branch, repo):
        local_head = _read_local_branch_head(repo, branch)
        if not local_head:
            return _finish(
                ok=False,
                status="not_configured",
                error=f"canonical branch refs/heads/{branch} not found in {repo}",
            )

        saved = load_git_backup_status(db, spec.project_id)
        same_target = (
            saved.get("remote_url") == remote_url
            and saved.get("remote_branch") == remote_branch
        )
        if (
            not force_check
            and same_target
            and saved.get("last_pushed_sha") == local_head
            and int(saved.get("consecutive_failures") or 0) == 0
        ):
            return _finish(
                ok=True,
                status="up_to_date",
                local_head_sha=local_head,
                pushed_sha=local_head,
                remote_head_sha=saved.get("remote_head_sha") or local_head,
                persist=False,
            )

        token: str | None = None
        token_env = cfg["token_env"]
        if token_env and remote_url.startswith(("https://", "http://")):
            token = os.environ.get(token_env, "").strip() or None
            if not token:
                return _finish(
                    ok=False,
                    status="missing_credentials",
                    local_head_sha=local_head,
                    error=f"credential environment variable '{token_env}' is not set",
                )

        timeout = float(cfg["timeout_seconds"])
        try:
            with _git_auth_env(remote_url, token=token, username=cfg["username"]) as env:
                remote_sha: str | None = None
                if force_check:
                    ls_ok, remote_sha, ls_err = _ls_remote_branch_sha(
                        repo, remote_url, remote_branch, env=env, timeout=min(timeout, 60.0)
                    )
                    if not ls_ok:
                        redacted = _redact_secret(ls_err, token)
                        return _finish(
                            ok=False,
                            status=_classify_push_failure(redacted),
                            local_head_sha=local_head,
                            error=redacted or "git ls-remote failed",
                        )
                    if remote_sha == local_head:
                        return _finish(
                            ok=True,
                            status="up_to_date",
                            local_head_sha=local_head,
                            pushed_sha=local_head,
                            remote_head_sha=remote_sha,
                        )

                refspec = f"refs/heads/{branch}:refs/heads/{remote_branch}"
                proc = subprocess.run(
                    ["git", "-C", str(repo), "push", "--no-tags", "--", remote_url, refspec],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=timeout,
                    check=False,
                )
                if proc.returncode == 0:
                    combined = f"{proc.stdout}\n{proc.stderr}"
                    st = "up_to_date" if "everything up-to-date" in combined.lower() else "pushed"
                    return _finish(
                        ok=True,
                        status=st,
                        local_head_sha=local_head,
                        pushed_sha=local_head,
                        remote_head_sha=local_head,
                    )
                redacted = _redact_secret(proc.stderr or proc.stdout, token)
                return _finish(
                    ok=False,
                    status=_classify_push_failure(redacted),
                    local_head_sha=local_head,
                    remote_head_sha=remote_sha,
                    error=redacted or f"git push exited with code {proc.returncode}",
                )
        except subprocess.TimeoutExpired:
            return _finish(
                ok=False,
                status="timeout",
                local_head_sha=local_head,
                error=f"git backup sync timed out after {int(timeout)}s",
            )
        except OSError as exc:
            return _finish(
                ok=False,
                status="push_failed",
                local_head_sha=local_head,
                error=_redact_secret(str(exc), token),
            )
