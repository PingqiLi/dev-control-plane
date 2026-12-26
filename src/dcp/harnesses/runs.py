"""Durable local Run lifecycle store, workspace isolation, PGID cancellation and GC."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any, Iterator
import uuid

from ..core.errors import ValidationError
from .stream_monitor import DEFAULT_PARTIAL_PREVIEW_CHARS, append_steer_message, inspect_run_events

ISOLATION_MODES = ("none", "scratch", "worktree")
TERMINAL_RUN_STATES = frozenset({"succeeded", "failed", "cancelled", "orphaned", "uncertain"})
RUN_STATES = ("running", "succeeded", "failed", "cancelled", "orphaned", "uncertain")
DEFAULT_MAX_RESPONSE_CHARS = 16000
_MAX_DIFF_BYTES = 2 * 1024 * 1024
_RUN_ID_RE = re.compile(r"r-[0-9a-f]{6,16}")


def runs_root(env=None) -> Path:
    src = os.environ if env is None else env
    state_dir = src.get("DCP_STATE_DIR")
    if state_dir:
        base = Path(state_dir).expanduser()
    else:
        home = src.get("HOME")
        base = (Path(home).expanduser() if home else Path.home()) / ".local/state/dcp"
    return base / "agent-runs"


def validate_run_id(run_id: str) -> str:
    value = str(run_id or "").strip()
    if not _RUN_ID_RE.fullmatch(value):
        raise ValidationError(f"invalid run_id: {run_id!r}")
    return value


def new_run_id() -> str:
    return f"r-{uuid.uuid4().hex[:8]}"


def run_dir_for(run_id: str, *, root: Path | None = None) -> Path:
    rid = validate_run_id(run_id)
    return (root or runs_root()) / rid


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _atomic_write_text(path: Path, text: str) -> None:
    _ensure_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n")


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


@contextmanager
def _run_lock(run_dir: Path) -> Iterator[None]:
    _ensure_private_dir(run_dir)
    lock_path = run_dir / ".lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def read_meta(run_dir: Path) -> dict[str, Any] | None:
    return _read_json(run_dir / "meta.json")


def read_receipt(run_dir: Path) -> dict[str, Any] | None:
    return _read_json(run_dir / "receipt.json")


def update_meta(run_dir: Path, updates: dict[str, Any]) -> dict[str, Any]:
    """Atomically merge metadata fields without downgrading an already terminal state."""
    with _run_lock(run_dir):
        current = read_meta(run_dir) or {}
        merged = dict(current)
        already_terminal = current.get("state") in TERMINAL_RUN_STATES
        for key, value in updates.items():
            if key == "state" and already_terminal and value not in TERMINAL_RUN_STATES:
                continue
            merged[key] = value
        merged["updated_at"] = time.time()
        _atomic_write_json(run_dir / "meta.json", merged)
        return merged


def _git_run(cwd: Path, *args: str, timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
        check=False,
    )


def prepare_isolation(
    run_id: str,
    run_dir: Path,
    *,
    isolation: str,
    base_workdir: Path,
) -> dict[str, Any]:
    """Prepare the effective working directory for `none`, `scratch`, or `worktree` isolation."""
    if isolation not in ISOLATION_MODES:
        raise ValidationError(f"invalid isolation mode: {isolation!r}")
    _ensure_private_dir(run_dir)
    if isolation == "none":
        return {
            "isolation": "none",
            "workdir": str(base_workdir),
            "original_workdir": str(base_workdir),
            "owns_workdir": False,
            "repo_root": None,
            "worktree_branch": None,
            "base_sha": None,
        }
    if isolation == "scratch":
        scratch = run_dir / "scratch"
        _ensure_private_dir(scratch)
        return {
            "isolation": "scratch",
            "workdir": str(scratch),
            "original_workdir": str(base_workdir),
            "owns_workdir": True,
            "repo_root": None,
            "worktree_branch": None,
            "base_sha": None,
        }

    # isolation == "worktree"
    top = _git_run(base_workdir, "rev-parse", "--show-toplevel")
    if top.returncode != 0 or not top.stdout.strip():
        raise ValidationError(f"--isolation worktree requires a Git repository: {base_workdir}")
    repo_root = Path(top.stdout.strip()).resolve()
    head = _git_run(repo_root, "rev-parse", "HEAD")
    if head.returncode != 0 or not head.stdout.strip():
        raise ValidationError(f"--isolation worktree requires a repository with at least one commit: {repo_root}")
    base_sha = head.stdout.strip()
    branch = f"dcp-agent/{run_id}"
    wt_path = run_dir / "worktree"
    added = _git_run(repo_root, "worktree", "add", "-b", branch, str(wt_path), base_sha, timeout=30.0)
    if added.returncode != 0:
        detail = (added.stderr or added.stdout).strip()[:300]
        raise ValidationError(f"failed to create isolated worktree: {detail}")
    return {
        "isolation": "worktree",
        "workdir": str(wt_path.resolve()),
        "original_workdir": str(base_workdir),
        "owns_workdir": True,
        "repo_root": str(repo_root),
        "worktree_branch": branch,
        "base_sha": base_sha,
    }


def cleanup_isolation(run_dir: Path, iso_info: dict[str, Any]) -> None:
    """Best-effort rollback of a newly prepared scratch dir or Git worktree/branch on launch failure."""
    if iso_info.get("owns_workdir") and iso_info.get("isolation") == "worktree":
        raw_repo = iso_info.get("repo_root")
        raw_wt = iso_info.get("workdir")
        branch = iso_info.get("worktree_branch")
        repo_root = Path(raw_repo) if isinstance(raw_repo, str) and raw_repo.strip() else None
        wt_path = Path(raw_wt) if isinstance(raw_wt, str) and raw_wt.strip() else None
        if repo_root is not None and repo_root.is_dir() and wt_path is not None and wt_path.exists():
            _git_run(repo_root, "worktree", "remove", "--force", str(wt_path), timeout=30.0)
        if repo_root is not None and repo_root.is_dir() and isinstance(branch, str) and branch.strip():
            _git_run(repo_root, "branch", "-D", branch, timeout=15.0)
    shutil.rmtree(run_dir, ignore_errors=True)


def _untracked_diff_and_stat(
    wt_path: Path,
    untracked_files: list[str],
    budget_bytes: int,
) -> tuple[list[str], list[str]]:
    """Collect unified diffs and stat lines for untracked worktree files within budget_bytes."""
    patch_parts: list[str] = []
    stat_lines: list[str] = []
    used = 0
    truncated = False
    for rel in sorted(untracked_files):
        fpath = wt_path / rel
        try:
            if not fpath.is_file():
                continue
            fsize = fpath.stat().st_size
        except OSError:
            continue
        if fsize == 0:
            stat_lines.append(f" {rel} | 0 (new untracked file)")
            chunk = f"diff --git a/{rel} b/{rel}\nnew file mode 100644\n--- /dev/null\n+++ b/{rel}\n"
            chunk_len = len(chunk.encode("utf-8", errors="replace"))
            if not truncated:
                if used + chunk_len <= budget_bytes:
                    patch_parts.append(chunk)
                    used += chunk_len
                else:
                    truncated = True
            continue
        if fsize > _MAX_DIFF_BYTES:
            stat_lines.append(f" {rel} | {fsize} bytes (untracked, omitted > 2 MiB)")
            note = f"diff --git a/{rel} b/{rel}\n# [untracked file omitted: {fsize} bytes exceeds 2 MiB]\n"
            if not truncated and used + len(note.encode("utf-8", errors="replace")) <= budget_bytes:
                patch_parts.append(note)
                used += len(note.encode("utf-8", errors="replace"))
            continue
        st_proc = _git_run(wt_path, "diff", "--no-index", "--stat", "--", "/dev/null", rel, timeout=10.0)
        if st_proc.returncode in (0, 1) and st_proc.stdout.strip():
            first_line = st_proc.stdout.splitlines()[0]
            stat_lines.append(first_line)
        else:
            stat_lines.append(f" {rel} | (untracked)")
        if not truncated:
            d_proc = _git_run(wt_path, "diff", "--no-index", "--", "/dev/null", rel, timeout=10.0)
            if d_proc.returncode in (0, 1) and d_proc.stdout:
                encoded = d_proc.stdout.encode("utf-8", errors="replace")
                if used + len(encoded) > budget_bytes:
                    remain = max(0, budget_bytes - used)
                    if remain > 0:
                        patch_parts.append(encoded[:remain].decode("utf-8", errors="ignore"))
                    patch_parts.append("\n# [diff truncated at 2 MiB]\n")
                    used = budget_bytes
                    truncated = True
                else:
                    patch_parts.append(d_proc.stdout)
                    used += len(encoded)
    return patch_parts, stat_lines


def collect_worktree_summary(run_dir: Path, meta: dict[str, Any], *, write_patch: bool = True) -> dict[str, Any] | None:
    if meta.get("isolation") != "worktree":
        return None
    raw_wt = meta.get("workdir")
    if not isinstance(raw_wt, str) or not raw_wt.strip():
        return None
    wt_path = Path(raw_wt)
    base_sha = str(meta.get("base_sha") or "")
    if not wt_path.is_dir() or not base_sha:
        return None
    head_proc = _git_run(wt_path, "rev-parse", "HEAD")
    head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else base_sha
    count_proc = _git_run(wt_path, "rev-list", "--count", f"{base_sha}..{head_sha}")
    committed_count = int(count_proc.stdout.strip()) if count_proc.returncode == 0 and count_proc.stdout.strip().isdigit() else 0
    porcelain = _git_run(wt_path, "-c", "core.quotepath=false", "status", "--porcelain", "-uall")
    dirty_lines = [line for line in porcelain.stdout.splitlines() if line.strip()] if porcelain.returncode == 0 else []
    dirty_files: set[str] = set()
    untracked_files: list[str] = []
    for line in dirty_lines:
        status_code = line[:2]
        entry = line[3:].strip()
        if " -> " in entry:
            entry = entry.split(" -> ", 1)[1].strip()
        if len(entry) >= 2 and entry[0] == '"' and entry[-1] == '"':
            entry = entry[1:-1]
        if entry:
            dirty_files.add(entry)
            if status_code == "??":
                untracked_files.append(entry)
    committed_diff = _git_run(wt_path, "diff", "--name-only", base_sha, head_sha)
    committed_files = {
        line.strip() for line in committed_diff.stdout.splitlines() if line.strip()
    } if committed_diff.returncode == 0 else set()
    changed_files = sorted(dirty_files | committed_files)
    stat_proc = _git_run(wt_path, "diff", "--stat", base_sha)
    diff_stat = stat_proc.stdout.strip() if stat_proc.returncode == 0 else ""
    diff_file: str | None = None
    patch_text = ""
    if changed_files:
        patch_proc = _git_run(wt_path, "diff", base_sha, timeout=20.0)
        patch_text = patch_proc.stdout if patch_proc.returncode == 0 else ""
        encoded_tracked = patch_text.encode("utf-8", errors="replace")
        already_truncated = len(encoded_tracked) > _MAX_DIFF_BYTES
        if already_truncated:
            patch_text = encoded_tracked[:_MAX_DIFF_BYTES].decode("utf-8", errors="ignore") + "\n# [diff truncated at 2 MiB]\n"
        if untracked_files:
            remaining_budget = 0 if already_truncated else max(0, _MAX_DIFF_BYTES - len(encoded_tracked))
            untracked_patches, untracked_stats = _untracked_diff_and_stat(
                wt_path, untracked_files, remaining_budget
            )
            if untracked_stats:
                extra_stat = "\n".join(untracked_stats)
                diff_stat = f"{diff_stat}\n{extra_stat}" if diff_stat else extra_stat
            if untracked_patches:
                sep = "\n" if patch_text and not patch_text.endswith("\n") else ""
                patch_text = patch_text + sep + "".join(untracked_patches)
        if patch_text and write_patch:
            diff_path = run_dir / "diff.patch"
            _atomic_write_text(diff_path, patch_text)
            diff_file = str(diff_path)
    return {
        "repo_root": meta.get("repo_root"),
        "path": str(wt_path),
        "branch": meta.get("worktree_branch"),
        "base_sha": base_sha,
        "head_sha": head_sha,
        "committed_commits": committed_count,
        "dirty": bool(dirty_lines),
        "changed_files": changed_files,
        "diff_stat": diff_stat,
        "has_changes": bool(changed_files or committed_count > 0),
        "diff_file": diff_file,
    }


def artifact_paths(run_dir: Path) -> dict[str, str | None]:
    resp = run_dir / "response.txt"
    partial = run_dir / "partial_response.txt"
    events = run_dir / "events.jsonl"
    diff = run_dir / "diff.patch"
    return {
        "run_dir": str(run_dir),
        "meta_file": str(run_dir / "meta.json"),
        "receipt_file": str(run_dir / "receipt.json"),
        "response_file": str(resp) if resp.is_file() else None,
        "partial_response_file": str(partial) if partial.is_file() else None,
        "events_file": str(events) if events.is_file() else None,
        "diff_file": str(diff) if diff.is_file() else None,
    }


def _compact_progress(meta: dict[str, Any]) -> dict[str, Any] | None:
    raw = meta.get("progress")
    if not isinstance(raw, dict):
        return None
    return {
        "phase": raw.get("phase"),
        "event_count": raw.get("event_count", 0),
        "tool_calls": raw.get("tool_calls", 0),
        "in_flight_tools": raw.get("in_flight_tools", 0),
        "last_event_type": raw.get("last_event_type") or "",
        "last_event_summary": raw.get("last_event_summary") or "",
    }


def _live_idle_seconds(meta: dict[str, Any], *, now: float | None = None) -> float | None:
    if meta.get("state") != "running":
        return None
    ts = now if now is not None else time.time()
    progress = meta.get("progress")
    last_at = (
        progress.get("last_activity_at")
        if isinstance(progress, dict) and isinstance(progress.get("last_activity_at"), (int, float))
        else meta.get("started_at") or meta.get("created_at")
    )
    if not isinstance(last_at, (int, float)):
        return None
    return round(max(0.0, ts - float(last_at)), 2)


def _read_partial_preview(run_dir: Path, max_chars: int = DEFAULT_PARTIAL_PREVIEW_CHARS) -> str | None:
    partial = run_dir / "partial_response.txt"
    if not partial.is_file():
        return None
    try:
        text = partial.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not text:
        return None
    if len(text) <= max_chars:
        return text
    return "..." + text[-max(1, max_chars - 3):]


def apply_context_hygiene(
    receipt: dict[str, Any],
    *,
    max_response_chars: int = DEFAULT_MAX_RESPONSE_CHARS,
) -> dict[str, Any]:
    """Return a shallow copy of a receipt with response bounded when max_response_chars > 0."""
    out = dict(receipt)
    response = out.get("response")
    if isinstance(response, str) and max_response_chars > 0 and len(response) > max_response_chars:
        resp_file = (out.get("artifacts") or {}).get("response_file")
        suffix = (
            f"\n... [truncated {len(response) - max_response_chars} chars; full response in {resp_file}]"
            if resp_file
            else f"\n... [truncated {len(response) - max_response_chars} chars]"
        )
        out["response"] = response[:max_response_chars] + suffix
        out["response_truncated"] = True
        out["response_chars"] = len(response)
    else:
        out["response_truncated"] = False
    return out


def create_run_record(
    *,
    meta: dict[str, Any],
    request_spec: dict[str, Any] | None = None,
    root: Path | None = None,
) -> tuple[str, Path, dict[str, Any]]:
    rid = validate_run_id(meta.get("run_id") or new_run_id())
    run_dir = run_dir_for(rid, root=root)
    _ensure_private_dir(run_dir)
    now = time.time()
    full_meta = {
        "run_id": rid,
        "state": "running",
        "created_at": now,
        "started_at": now,
        "updated_at": now,
        "finished_at": None,
        "pid": None,
        "pgid": None,
        "session_id": None,
        **meta,
    }
    with _run_lock(run_dir):
        _atomic_write_json(run_dir / "meta.json", full_meta)
        if request_spec is not None:
            _atomic_write_json(run_dir / "request.json", request_spec)
    return rid, run_dir, full_meta


def finalize_run(run_dir: Path, receipt: dict[str, Any]) -> dict[str, Any]:
    """Persist response.txt, worktree summary, receipt.json and terminal meta.json."""
    meta = read_meta(run_dir) or {}
    final_state = receipt.get("state")
    if final_state not in TERMINAL_RUN_STATES:
        if receipt.get("cancelled"):
            final_state = "cancelled"
        elif receipt.get("uncertain"):
            final_state = "uncertain"
        elif receipt.get("ok"):
            final_state = "succeeded"
        else:
            final_state = "failed"
    with _run_lock(run_dir):
        current = read_meta(run_dir) or meta
        current_state = current.get("state")
        if current_state in TERMINAL_RUN_STATES:
            existing_receipt = read_receipt(run_dir)
            if existing_receipt is not None and current_state != final_state:
                return existing_receipt
            if current_state == "cancelled" and final_state != "cancelled":
                final_state = "cancelled"
        response = receipt.get("response")
        if isinstance(response, str) and response:
            _atomic_write_text(run_dir / "response.txt", response)
        if final_state == "succeeded":
            try:
                (run_dir / "partial_response.txt").unlink(missing_ok=True)
            except OSError:
                pass
        wt_summary = collect_worktree_summary(run_dir, current)
        now = time.time()
        final_receipt = dict(receipt)
        final_receipt["run_id"] = current.get("run_id") or run_dir.name
        final_receipt["state"] = final_state
        final_receipt["isolation"] = current.get("isolation", "none")
        if not final_receipt.get("session_id") and current.get("session_id"):
            final_receipt["session_id"] = current["session_id"]
        if final_receipt.get("progress") is None and current.get("progress") is not None:
            final_receipt["progress"] = current["progress"]
        if "resumable" not in final_receipt or final_receipt["resumable"] is None:
            final_receipt["resumable"] = bool(final_receipt.get("session_id")) and not bool(current.get("ephemeral"))
        if final_state == "cancelled" and not final_receipt.get("error_code"):
            final_receipt["ok"] = False
            final_receipt["error_code"] = "cancelled"
            final_receipt["error"] = final_receipt.get("error") or "cancelled"
        if wt_summary is not None:
            final_receipt["worktree"] = wt_summary
        final_receipt["artifacts"] = artifact_paths(run_dir)
        _atomic_write_json(run_dir / "receipt.json", final_receipt)
        updated = {
            **current,
            "state": final_state,
            "finished_at": current.get("finished_at") or now,
            "updated_at": now,
            "harness": final_receipt.get("harness") or current.get("harness"),
            "model": final_receipt.get("model") if final_receipt.get("model") is not None else current.get("model"),
            "effort": final_receipt.get("effort") if final_receipt.get("effort") is not None else current.get("effort"),
            "target_source": final_receipt.get("target_source") or current.get("target_source"),
            "session_id": final_receipt.get("session_id") or current.get("session_id"),
            "transport": final_receipt.get("transport") or current.get("transport"),
            "capabilities": final_receipt.get("capabilities") or current.get("capabilities"),
            "resumable": bool(final_receipt.get("resumable")),
            "progress": final_receipt.get("progress") if final_receipt.get("progress") is not None else current.get("progress"),
            "timeout_kind": final_receipt.get("timeout_kind"),
            "ok": bool(final_receipt.get("ok")),
            "error_code": final_receipt.get("error_code"),
            "error": final_receipt.get("error"),
            "elapsed_s": final_receipt.get("elapsed_s"),
        }
        _atomic_write_json(run_dir / "meta.json", updated)
    # Remove request.json once settled so prompts do not linger unnecessarily.
    try:
        (run_dir / "request.json").unlink(missing_ok=True)
    except OSError:
        pass
    return final_receipt


_DETACH_LAUNCHER = (
    "import os, subprocess, sys; "
    "log_path = sys.argv[-1]; "
    "fd = os.open(log_path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600); "
    "p = subprocess.Popen(sys.argv[1:-1], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, "
    "stderr=fd, start_new_session=True, close_fds=True); "
    "os.close(fd); "
    "print(p.pid)"
)


def spawn_background_worker(run_dir: Path) -> tuple[int, int]:
    """Spawn a detached, PID-1-adopted session-leading worker process (zero zombies)."""
    pkg_root = str(Path(__file__).resolve().parents[2])
    worker_env = dict(os.environ)
    existing_pp = worker_env.get("PYTHONPATH", "")
    parts = [p for p in existing_pp.split(os.pathsep) if p]
    if pkg_root not in parts:
        worker_env["PYTHONPATH"] = os.pathsep.join([pkg_root, *parts])
    log_path = run_dir / "supervisor.log"
    launcher = subprocess.run(
        [
            sys.executable,
            "-c",
            _DETACH_LAUNCHER,
            sys.executable,
            "-m",
            "dcp.harnesses.run_worker",
            str(run_dir),
            str(log_path),
        ],
        env=worker_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    raw_pid = launcher.stdout.strip()
    if launcher.returncode != 0 or not raw_pid.isdigit():
        detail = (launcher.stderr or launcher.stdout).strip()[:300]
        raise ValidationError(f"failed to launch background worker: {detail}")
    pid = int(raw_pid)
    pgid = pid  # Guaranteed by start_new_session=True on POSIX.
    update_meta(run_dir, {"pid": pid, "pgid": pgid})
    return pid, pgid


def _pid_alive(pid: int | None) -> bool:
    if not isinstance(pid, int) or pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _pgid_alive(pgid: int | None) -> bool:
    if not isinstance(pgid, int) or pgid <= 1:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def reconcile_run(run_dir: Path) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Sync metadata with receipt.json and detect unexpectedly dead background supervisors."""
    meta = read_meta(run_dir)
    if meta is None:
        raise ValidationError(f"run not found: {run_dir.name}")
    receipt = read_receipt(run_dir)
    if meta.get("state") in TERMINAL_RUN_STATES:
        return meta, receipt
    if receipt is not None:
        state = receipt.get("state")
        if state not in TERMINAL_RUN_STATES:
            state = "uncertain" if receipt.get("uncertain") else ("succeeded" if receipt.get("ok") else "failed")
        meta = update_meta(
            run_dir,
            {
                "state": state,
                "finished_at": meta.get("finished_at") or time.time(),
                "harness": receipt.get("harness") or meta.get("harness"),
                "model": receipt.get("model") if receipt.get("model") is not None else meta.get("model"),
                "effort": receipt.get("effort") if receipt.get("effort") is not None else meta.get("effort"),
                "target_source": receipt.get("target_source") or meta.get("target_source"),
                "session_id": receipt.get("session_id") or meta.get("session_id"),
                "ok": bool(receipt.get("ok")),
                "error_code": receipt.get("error_code"),
                "error": receipt.get("error"),
                "elapsed_s": receipt.get("elapsed_s"),
            },
        )
        return meta, receipt

    pid = meta.get("pid")
    pgid = meta.get("pgid")
    alive = _pid_alive(pid) or _pgid_alive(pgid)
    stale_unspawned = pid is None and (time.time() - float(meta.get("created_at") or 0)) > 30.0
    if (pid is not None and not alive) or stale_unspawned:
        # Re-read receipt once to avoid racing with a supervisor that just finished and exited.
        receipt = read_receipt(run_dir)
        if receipt is not None:
            return reconcile_run(run_dir)
        orphan_receipt = finalize_run(
            run_dir,
            {
                "ok": False,
                "state": "orphaned",
                "harness": meta.get("harness"),
                "model": meta.get("model"),
                "effort": meta.get("effort", ""),
                "target_source": meta.get("target_source"),
                "profile": meta.get("profile"),
                "workdir": meta.get("workdir"),
                "sandbox": bool(meta.get("sandbox")),
                "depth": meta.get("depth", 1),
                "permission": meta.get("permission"),
                "session_id": meta.get("session_id"),
                "response": "",
                "structured_output": None,
                "denied_actions": [],
                "usage": None,
                "elapsed_s": round(max(0.0, time.time() - float(meta.get("started_at") or time.time())), 2),
                "exit_code": None,
                "uncertain": True,
                "error_code": "run_orphaned",
                "error": "background supervisor exited unexpectedly without writing a receipt",
            },
        )
        return read_meta(run_dir) or meta, orphan_receipt
    return meta, None


def list_runs(
    *,
    root: Path | None = None,
    state: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    base = root or runs_root()
    if not base.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    for child in base.iterdir():
        if not child.is_dir() or not _RUN_ID_RE.fullmatch(child.name):
            continue
        if not (child / "meta.json").is_file():
            continue
        try:
            meta, _ = reconcile_run(child)
        except (ValidationError, OSError):
            continue
        if state and meta.get("state") != state:
            continue
        now = time.time()
        entries.append(
            {
                "run_id": meta["run_id"],
                "state": meta.get("state"),
                "harness": meta.get("harness"),
                "model": meta.get("model"),
                "effort": meta.get("effort", ""),
                "isolation": meta.get("isolation", "none"),
                "workdir": meta.get("workdir"),
                "session_id": meta.get("session_id"),
                "transport": meta.get("transport"),
                "resumable": bool(meta.get("session_id")) and not bool(meta.get("ephemeral")),
                "parent_run_id": meta.get("parent_run_id"),
                "permission": (meta.get("permission") or {}).get("effective"),
                "pid": meta.get("pid"),
                "pgid": meta.get("pgid"),
                "created_at": meta.get("created_at"),
                "finished_at": meta.get("finished_at"),
                "elapsed_s": (
                    meta.get("elapsed_s")
                    if meta.get("elapsed_s") is not None
                    else round(max(0.0, now - float(meta.get("started_at") or now)), 2)
                    if meta.get("state") == "running"
                    else None
                ),
                "idle_s": _live_idle_seconds(meta, now=now),
                "progress": _compact_progress(meta),
                "error_code": meta.get("error_code"),
                "artifacts": artifact_paths(child),
            }
        )
    entries.sort(key=lambda item: float(item.get("created_at") or 0.0), reverse=True)
    return entries[: max(1, limit)] if limit > 0 else entries


def wait_for_runs(
    run_ids: list[str],
    *,
    root: Path | None = None,
    any_one: bool = False,
    timeout_sec: float | None = None,
    poll_interval: float = 0.1,
    max_response_chars: int = DEFAULT_MAX_RESPONSE_CHARS,
) -> dict[str, Any]:
    if not run_ids:
        raise ValidationError("provide at least one run_id")
    ordered_ids = [validate_run_id(rid) for rid in dict.fromkeys(run_ids)]
    dirs = {rid: run_dir_for(rid, root=root) for rid in ordered_ids}
    for rid, rdir in dirs.items():
        if not (rdir / "meta.json").is_file():
            raise ValidationError(f"run not found: {rid}")

    deadline = None if timeout_sec is None else (time.monotonic() + timeout_sec)
    while True:
        completed: list[dict[str, Any]] = []
        pending: list[dict[str, Any]] = []
        for rid in ordered_ids:
            meta, receipt = reconcile_run(dirs[rid])
            if meta.get("state") in TERMINAL_RUN_STATES:
                doc = receipt if receipt is not None else {**meta, "ok": meta.get("state") == "succeeded"}
                completed.append(apply_context_hygiene(doc, max_response_chars=max_response_chars))
            else:
                now = time.time()
                started_at = meta.get("started_at")
                pending_entry: dict[str, Any] = {
                    "run_id": rid,
                    "state": meta.get("state"),
                    "harness": meta.get("harness"),
                    "model": meta.get("model"),
                    "effort": meta.get("effort", ""),
                    "pid": meta.get("pid"),
                    "started_at": started_at,
                    "elapsed_s": round(max(0.0, now - float(started_at)), 2) if isinstance(started_at, (int, float)) else None,
                    "idle_s": _live_idle_seconds(meta, now=now),
                    "session_id": meta.get("session_id"),
                    "transport": meta.get("transport"),
                    "capabilities": meta.get("capabilities"),
                }
                progress = _compact_progress(meta)
                if progress is not None:
                    pending_entry["progress"] = progress
                pending.append(pending_entry)
        done = (bool(completed) if any_one else not pending)
        if done:
            any_uncertain = any(bool(item.get("uncertain")) or item.get("state") in ("uncertain", "orphaned") for item in completed)
            all_ok = bool(completed) and all(bool(item.get("ok")) for item in completed)
            return {
                "ok": all_ok,
                "timed_out": False,
                "uncertain": any_uncertain,
                "mode": "any" if any_one else "all",
                "completed": completed,
                "pending": pending,
                "counts": {
                    "requested": len(ordered_ids),
                    "completed": len(completed),
                    "pending": len(pending),
                    "succeeded": sum(1 for item in completed if item.get("ok")),
                    "failed": sum(1 for item in completed if not item.get("ok")),
                },
            }
        if deadline is not None and time.monotonic() >= deadline:
            return {
                "ok": False,
                "timed_out": True,
                "uncertain": False,
                "mode": "any" if any_one else "all",
                "completed": completed,
                "pending": pending,
                "counts": {
                    "requested": len(ordered_ids),
                    "completed": len(completed),
                    "pending": len(pending),
                    "succeeded": sum(1 for item in completed if item.get("ok")),
                    "failed": sum(1 for item in completed if not item.get("ok")),
                },
            }
        sleep_for = poll_interval
        if deadline is not None:
            sleep_for = min(sleep_for, max(0.01, deadline - time.monotonic()))
        time.sleep(sleep_for)


def inspect_run(
    run_id: str,
    *,
    root: Path | None = None,
    tail: int = 10,
    include_partial: bool = False,
    max_response_chars: int = DEFAULT_MAX_RESPONSE_CHARS,
) -> dict[str, Any]:
    """Return a strictly bounded liveness and tail-event inspection snapshot for one run."""
    if tail < 0:
        raise ValidationError("--tail must be non-negative")
    if max_response_chars < 0:
        raise ValidationError("--max-response-chars must be non-negative")
    rid = validate_run_id(run_id)
    rdir = run_dir_for(rid, root=root)
    meta, receipt = reconcile_run(rdir)
    now = time.time()
    started_at = meta.get("started_at")
    elapsed_s = (
        meta.get("elapsed_s")
        if meta.get("elapsed_s") is not None
        else round(max(0.0, now - float(started_at)), 2)
        if isinstance(started_at, (int, float))
        else None
    )
    events, events_truncated = inspect_run_events(rdir, tail=tail)
    session_id = meta.get("session_id") or (receipt or {}).get("session_id")
    out: dict[str, Any] = {
        "run_id": rid,
        "state": meta.get("state"),
        "harness": meta.get("harness"),
        "model": meta.get("model"),
        "effort": meta.get("effort", ""),
        "isolation": meta.get("isolation", "none"),
        "workdir": meta.get("workdir"),
        "permission": (meta.get("permission") or {}).get("effective"),
        "session_id": session_id,
        "transport": meta.get("transport"),
        "capabilities": meta.get("capabilities"),
        "resumable": bool(session_id) and not bool(meta.get("ephemeral")),
        "elapsed_s": elapsed_s,
        "idle_s": _live_idle_seconds(meta, now=now),
        "timeout_sec": meta.get("timeout_sec"),
        "idle_timeout_sec": meta.get("idle_timeout_sec"),
        "error_code": meta.get("error_code"),
        "error": meta.get("error"),
        "progress": _compact_progress(meta),
        "recent_events": events,
        "recent_events_truncated": events_truncated,
        "artifacts": artifact_paths(rdir),
    }
    if include_partial:
        partial_path = rdir / "partial_response.txt"
        resp_path = rdir / "response.txt"
        src = partial_path if partial_path.is_file() else (resp_path if resp_path.is_file() else None)
        if src is not None:
            raw = src.read_text(encoding="utf-8", errors="replace")
            if max_response_chars > 0 and len(raw) > max_response_chars:
                out["partial_response"] = raw[:max_response_chars] + f"\n... [truncated {len(raw) - max_response_chars} chars; full in {src}]"
                out["partial_response_truncated"] = True
            else:
                out["partial_response"] = raw
                out["partial_response_truncated"] = False
        else:
            out["partial_response"] = ""
            out["partial_response_truncated"] = False
    return out


def steer_run(run_id: str, prompt: str, *, root: Path | None = None) -> dict[str, Any]:
    """Queue a live mid-turn steer prompt for a running protocol-backed agent run."""
    text = str(prompt or "").strip()
    if not text:
        raise ValidationError("steer prompt must not be empty")
    rid = validate_run_id(run_id)
    rdir = run_dir_for(rid, root=root)
    meta, _ = reconcile_run(rdir)
    if meta.get("state") != "running":
        raise ValidationError(
            f"run {rid} is in state {meta.get('state')!r}, not running; use `dcp agent call --resume {rid}` instead"
        )
    caps = meta.get("capabilities")
    if isinstance(caps, dict) and caps.get("steer") is False:
        transport = meta.get("transport") or "cli"
        raise ValidationError(
            f"run {rid} (transport={transport}) does not support live mid-turn steering; "
            f"use `dcp agent cancel {rid}` followed by `dcp agent call --resume {rid}`"
        )
    entry = append_steer_message(rdir, text)
    return {
        "ok": True,
        "run_id": rid,
        "steer_id": entry["steer_id"],
        "queued": True,
        "transport": meta.get("transport"),
        "session_id": meta.get("session_id"),
    }


def cancel_run(run_id: str, *, root: Path | None = None, grace_sec: float = 2.5) -> dict[str, Any]:
    rid = validate_run_id(run_id)
    rdir = run_dir_for(rid, root=root)
    meta, receipt = reconcile_run(rdir)
    if meta.get("state") in TERMINAL_RUN_STATES:
        sid = meta.get("session_id") or (receipt or {}).get("session_id")
        return {
            "run_id": rid,
            "state": meta["state"],
            "already_terminal": True,
            "signaled": False,
            "session_id": sid,
            "resumable": bool(sid) and not bool(meta.get("ephemeral")),
        }

    pgid = meta.get("pgid")
    pid = meta.get("pid")
    own_pgid = os.getpgid(0)
    signaled = False
    killed = False

    if isinstance(pgid, int) and pgid > 1 and pgid != own_pgid:
        try:
            os.killpg(pgid, signal.SIGTERM)
            signaled = True
        except (ProcessLookupError, PermissionError):
            pass
        if signaled:
            deadline = time.monotonic() + max(0.05, grace_sec)
            while time.monotonic() < deadline and _pgid_alive(pgid):
                time.sleep(0.05)
            if _pgid_alive(pgid):
                try:
                    os.killpg(pgid, signal.SIGKILL)
                    killed = True
                except (ProcessLookupError, PermissionError):
                    pass
    elif isinstance(pid, int) and pid > 1 and pid != os.getpid():
        try:
            os.kill(pid, signal.SIGTERM)
            signaled = True
        except (ProcessLookupError, PermissionError):
            pass
        if signaled:
            deadline = time.monotonic() + max(0.05, grace_sec)
            while time.monotonic() < deadline and _pid_alive(pid):
                time.sleep(0.05)
            if _pid_alive(pid):
                try:
                    os.kill(pid, signal.SIGKILL)
                    killed = True
                except (ProcessLookupError, PermissionError):
                    pass

    # If the background supervisor already flushed its own lossless receipt, preserve it without overwriting.
    settled = read_receipt(rdir)
    latest_meta = read_meta(rdir) or meta
    if settled is None:
        sid = latest_meta.get("session_id") or (receipt or {}).get("session_id")
        settled = finalize_run(
            rdir,
            {
                "ok": False,
                "state": "cancelled",
                "cancelled": True,
                "harness": latest_meta.get("harness"),
                "model": latest_meta.get("model"),
                "effort": latest_meta.get("effort", ""),
                "target_source": latest_meta.get("target_source"),
                "profile": latest_meta.get("profile"),
                "workdir": latest_meta.get("workdir"),
                "sandbox": bool(latest_meta.get("sandbox")),
                "depth": latest_meta.get("depth", 1),
                "permission": latest_meta.get("permission"),
                "session_id": sid,
                "resumable": bool(sid) and not bool(latest_meta.get("ephemeral")),
                "progress": latest_meta.get("progress"),
                "partial_response_preview": _read_partial_preview(rdir),
                "response": "",
                "structured_output": None,
                "denied_actions": [],
                "usage": None,
                "elapsed_s": round(max(0.0, time.time() - float(latest_meta.get("started_at") or time.time())), 2),
                "exit_code": None,
                "uncertain": False,
                "error_code": "cancelled",
                "error": "cancelled by user",
            },
        )
    actual_state = settled.get("state") or "cancelled"
    final_sid = settled.get("session_id") or latest_meta.get("session_id")
    return {
        "run_id": rid,
        "state": actual_state,
        "already_terminal": actual_state != "cancelled",
        "signaled": signaled,
        "force_killed": killed,
        "session_id": final_sid,
        "resumable": bool(final_sid) and not bool(latest_meta.get("ephemeral")),
    }


def _worktree_has_unmerged_or_dirty(meta: dict[str, Any]) -> bool:
    raw_wt = meta.get("workdir")
    raw_repo = meta.get("repo_root")
    if not isinstance(raw_wt, str) or not raw_wt.strip():
        return False
    wt_path = Path(raw_wt)
    repo_root = Path(raw_repo) if isinstance(raw_repo, str) and raw_repo.strip() else None
    base_sha = str(meta.get("base_sha") or "")
    if not wt_path.is_dir():
        return False
    status = _git_run(wt_path, "status", "--porcelain")
    if status.returncode != 0 or status.stdout.strip():
        return True
    head = _git_run(wt_path, "rev-parse", "HEAD")
    if head.returncode != 0:
        return True
    head_sha = head.stdout.strip()
    if base_sha and head_sha != base_sha:
        if repo_root is None or not repo_root.is_dir():
            return True
        # Check if commits are already merged into repo_root HEAD.
        merged = _git_run(repo_root, "merge-base", "--is-ancestor", head_sha, "HEAD")
        if merged.returncode != 0:
            return True
    return False


def gc_runs(
    *,
    root: Path | None = None,
    older_than_hours: float = 24.0,
    remove_all: bool = False,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    base = root or runs_root()
    if not base.is_dir():
        return {"dry_run": dry_run, "removed": [], "skipped": []}
    now = time.time()
    cutoff = now if remove_all else (now - max(0.0, older_than_hours) * 3600.0)
    all_metas: dict[str, tuple[Path, dict[str, Any]]] = {}
    for child in sorted(base.iterdir()):
        if not child.is_dir() or not _RUN_ID_RE.fullmatch(child.name) or not (child / "meta.json").is_file():
            continue
        try:
            meta, _ = reconcile_run(child)
            all_metas[child.name] = (child, meta)
        except (ValidationError, OSError):
            continue

    # Protect any workdir still referenced by an active run or a run within the retention window.
    active_workdirs: set[str] = set()
    retained_workdirs: set[str] = set()
    for _, meta in all_metas.values():
        raw_wd = meta.get("workdir")
        if not isinstance(raw_wd, str) or not raw_wd.strip():
            continue
        norm_wd = os.path.normpath(raw_wd)
        if meta.get("state") == "running":
            active_workdirs.add(norm_wd)
            continue
        ts = float(meta.get("finished_at") or meta.get("updated_at") or meta.get("created_at") or 0.0)
        if not remove_all and ts > cutoff:
            retained_workdirs.add(norm_wd)

    removed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for rid, (rdir, meta) in all_metas.items():
        if meta.get("state") == "running":
            skipped.append({"run_id": rid, "reason": "still_running"})
            continue
        ts = float(meta.get("finished_at") or meta.get("updated_at") or meta.get("created_at") or 0.0)
        if not remove_all and ts > cutoff:
            skipped.append({"run_id": rid, "reason": "within_retention_window"})
            continue
        raw_wd = meta.get("workdir")
        norm_wd = os.path.normpath(raw_wd) if isinstance(raw_wd, str) and raw_wd.strip() else ""
        if meta.get("owns_workdir") and norm_wd and norm_wd in active_workdirs:
            skipped.append({"run_id": rid, "reason": "workdir_in_use_by_active_run"})
            continue
        if meta.get("owns_workdir") and norm_wd and norm_wd in retained_workdirs:
            skipped.append({"run_id": rid, "reason": "workdir_in_use_by_retained_run"})
            continue
        if meta.get("isolation") == "worktree" and meta.get("owns_workdir") and not force:
            if _worktree_has_unmerged_or_dirty(meta):
                skipped.append({"run_id": rid, "reason": "worktree_has_changes", "workdir": meta.get("workdir")})
                continue

        entry = {"run_id": rid, "isolation": meta.get("isolation", "none"), "workdir": meta.get("workdir")}
        if not dry_run:
            if meta.get("isolation") == "worktree" and meta.get("owns_workdir"):
                raw_repo = meta.get("repo_root")
                repo_root = Path(raw_repo) if isinstance(raw_repo, str) and raw_repo.strip() else None
                wt_path = Path(raw_wd) if isinstance(raw_wd, str) and raw_wd.strip() else None
                branch = meta.get("worktree_branch")
                if repo_root is not None and repo_root.is_dir() and wt_path is not None and wt_path.exists():
                    _git_run(repo_root, "worktree", "remove", "--force", str(wt_path), timeout=30.0)
                if repo_root is not None and repo_root.is_dir() and isinstance(branch, str) and branch.strip():
                    _git_run(repo_root, "branch", "-D", branch, timeout=15.0)
            shutil.rmtree(rdir, ignore_errors=True)
        removed.append(entry)
    return {"dry_run": dry_run, "removed": removed, "skipped": skipped}
