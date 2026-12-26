"""Session-scoped workspace freshness state, compaction recovery & dirty-mirror stall tracking.

Design invariants:
- Pure Python standard library only (zero heavy `dcp.server`/`dcp.core` imports) so
  `dcp hook post-compact`, `dcp hook guard-watch`, `dcp hook session-start`, and
  `dcp hook task-watch` cold-start well under 100 ms.
- Zero network I/O on all hook paths; fail-open (`{}` + exit 0) on unexpected errors.
"""

from __future__ import annotations

import datetime
import fcntl
import hashlib
import json
import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

DEFAULT_GUARD_WATCH_CACHE_SECONDS = 15.0
DEFAULT_DIRTY_STALL_WARN_SKIPS = 10
DEFAULT_DIRTY_STALL_WARN_SECONDS = 1800.0
_SESSION_STATE_TTL_SECONDS = 7 * 86400
_TRANSCRIPT_SCAN_BUDGET_BYTES = 4 * 1024 * 1024
_TRANSCRIPT_CHUNK_BYTES = 256 * 1024
_COMPACTION_TYPES: frozenset[str] = frozenset({"compacted", "context_compacted"})
_GUARD_EVENT_NAMES: frozenset[str] = frozenset(
    {"SessionStart", "SubagentStart", "UserPromptSubmit", "PreToolUse", "PreInvocation"}
)


def _utc_iso(ts: float | None = None) -> str:
    dt = (
        datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
        if ts is not None
        else datetime.datetime.now(datetime.timezone.utc)
    )
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_key(raw: str) -> str:
    cleaned = "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in raw.strip()).strip("._-")
    if not cleaned:
        return "default"
    if len(cleaned) <= 96:
        return cleaned
    digest = hashlib.sha256(raw.encode("utf-8", errors="ignore")).hexdigest()[:16]
    return f"{cleaned[:72]}_{digest}"


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError):
        return {}


@contextmanager
def _file_lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _atomic_write_json(path: Path, data: Any) -> None:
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


def _state_dir() -> Path:
    from .workspace_guard import guard_state_dir

    return guard_state_dir()


def _sessions_dir() -> Path:
    return _state_dir() / "sessions"


def _mirror_status_path() -> Path:
    return _state_dir() / "mirror-status.json"


# ---------------------------------------------------------------------------
# Mirror dirty-streak state & stall diagnostics
# ---------------------------------------------------------------------------


def record_mirror_sync_status(
    project_id: str,
    status: str,
    *,
    head_sha: str = "",
    target_sha: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    """Persist mirror-sync outcome and consecutive dirty-skip streaks."""
    pid = str(project_id or "").strip()
    if not pid:
        return {}
    ts = time.time() if now is None else float(now)
    path = _mirror_status_path()
    try:
        with _file_lock(path.with_suffix(".lock")):
            doc = _read_json_dict(path)
            projects = doc.get("projects") if isinstance(doc.get("projects"), dict) else {}
            prev = projects.get(pid) if isinstance(projects.get(pid), dict) else {}
            entry: dict[str, Any] = {
                "project_id": pid,
                "status": status,
                "head_sha": head_sha or str(prev.get("head_sha") or ""),
                "target_sha": target_sha or str(prev.get("target_sha") or ""),
                "updated_at": _utc_iso(ts),
                "updated_epoch": ts,
            }
            if status.startswith("skipped_"):
                entry["skipped_since_epoch"] = prev.get("skipped_since_epoch") or ts
                entry["consecutive_skips"] = int(prev.get("consecutive_skips") or 0) + 1
            if status == "skipped_dirty":
                dirty_since = prev.get("dirty_since_epoch")
                if not isinstance(dirty_since, (int, float)) or dirty_since <= 0:
                    dirty_since = ts
                prev_skips = prev.get("consecutive_dirty_skips")
                skips = (int(prev_skips) if isinstance(prev_skips, int) and prev_skips >= 0 else 0) + 1
                entry["dirty_since_epoch"] = float(dirty_since)
                entry["dirty_since"] = _utc_iso(float(dirty_since))
                entry["consecutive_dirty_skips"] = skips
            elif status in ("updated", "up_to_date"):
                entry["dirty_since_epoch"] = None
                entry["dirty_since"] = None
                entry["consecutive_dirty_skips"] = 0
            else:
                entry["dirty_since_epoch"] = prev.get("dirty_since_epoch")
                entry["dirty_since"] = prev.get("dirty_since")
                entry["consecutive_dirty_skips"] = int(prev.get("consecutive_dirty_skips") or 0)
            projects[pid] = entry
            _atomic_write_json(path, {"version": 1, "updated_at": _utc_iso(ts), "projects": projects})
            return entry
    except OSError:
        return {}


def load_mirror_sync_status(project_id: str | None = None) -> dict[str, Any]:
    doc = _read_json_dict(_mirror_status_path())
    projects = doc.get("projects") if isinstance(doc.get("projects"), dict) else {}
    if project_id is not None:
        entry = projects.get(project_id)
        return entry if isinstance(entry, dict) else {}
    return {k: v for k, v in projects.items() if isinstance(k, str) and isinstance(v, dict)}


def evaluate_mirror_dirty_stall(
    mirror_info: dict[str, Any],
    sync_state: dict[str, Any] | None = None,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Compute dirty-mirror stall telemetry for doctor & SessionStart alerts."""
    ts = time.time() if now is None else float(now)
    state = sync_state if isinstance(sync_state, dict) else load_mirror_sync_status(str(mirror_info.get("project_id") or ""))
    clean = bool(mirror_info.get("clean", True))
    if clean:
        return {
            "dirty_since": None,
            "dirty_duration_seconds": 0,
            "consecutive_dirty_skips": 0,
            "dirty_stall": False,
        }

    skips = int(state.get("consecutive_dirty_skips") or 0) if isinstance(state, dict) else 0
    dirty_epoch = state.get("dirty_since_epoch") if isinstance(state, dict) else None
    duration = max(0, int(ts - float(dirty_epoch))) if isinstance(dirty_epoch, (int, float)) and dirty_epoch > 0 else 0
    behind = mirror_info.get("behind_count")
    threshold = int(mirror_info.get("behind_warn_commits") or 20)
    stale_or_missing = bool(mirror_info.get("stale_guard_files") or mirror_info.get("missing_guard_files"))
    stalled = (
        stale_or_missing
        or (isinstance(behind, int) and behind >= threshold)
        or skips >= DEFAULT_DIRTY_STALL_WARN_SKIPS
        or duration >= DEFAULT_DIRTY_STALL_WARN_SECONDS
    )
    return {
        "dirty_since": state.get("dirty_since") if isinstance(state, dict) else None,
        "dirty_duration_seconds": duration,
        "consecutive_dirty_skips": skips,
        "dirty_stall": stalled,
    }


def _format_duration_short(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s"
    minutes, _ = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m"
    hours, rem_m = divmod(minutes, 60)
    return f"{hours}h{rem_m}m" if rem_m else f"{hours}h"


def format_dirty_mirror_notice(
    mirror_repo_path: str,
    stall: dict[str, Any],
    behind_count: int | None = None,
) -> str | None:
    if not stall.get("dirty_stall"):
        return None
    parts: list[str] = []
    skips = int(stall.get("consecutive_dirty_skips") or 0)
    if skips > 0:
        parts.append(f"已连续跳过自动同步 {skips} 次")
    dur = int(stall.get("dirty_duration_seconds") or 0)
    if dur > 0:
        parts.append(f"持续 {_format_duration_short(dur)}")
    if isinstance(behind_count, int) and behind_count > 0:
        parts.append(f"落后 {behind_count} 个提交")
    detail = "，".join(parts) if parts else "自动快进已停滞"
    return (
        f"- 主镜像 `{mirror_repo_path}` 因本地工作树脏改动导致同步卡滞（{detail}）；"
        "请清理或转存本地改动到独立 worktree 以恢复 `mirror-sync` 自动快进。"
    )


def collect_doctor_guard_warnings(
    mirrors: list[dict[str, Any]],
    hooks: dict[str, Any],
    supported_hosts: tuple[str, ...],
) -> list[str]:
    """Build actionable mirror-stall, compaction-coverage and Codex-trust doctor warnings."""
    warnings: list[str] = []
    if not mirrors:
        warnings.append("No local mirrors registered yet. Run `dcp project init` or `dcp mirror register`.")
    for m in mirrors:
        if m.get("relation") in ("ahead", "diverged"):
            warnings.append(
                f"Mirror '{m['project_id']}' {m['relation']} (ahead={m['ahead_count']}, "
                f"behind={m['behind_count']}, skipped={m['consecutive_skips']}). "
                "Preserve local commits and reconcile the branch before resuming fast-forward sync."
            )
        elif m.get("dirty_stall"):
            skips = m.get("consecutive_dirty_skips") or 0
            dur = _format_duration_short(int(m.get("dirty_duration_seconds") or 0))
            warnings.append(
                f"Mirror '{m['project_id']}' auto-ff is stalled by dirty working tree "
                f"(skips={skips}, duration={dur}, behind={m.get('behind_count')}, "
                f"stale={m.get('stale_guard_files')}). Clean or move local edits into a worktree."
            )
        elif not m.get("healthy"):
            warnings.append(
                f"Mirror '{m['project_id']}' needs attention (behind={m.get('behind_count')}, "
                f"clean={m.get('clean')}, stale={m.get('stale_guard_files')}, issue={m.get('issue')})."
            )

    if not hooks["antigravity"].get("installed"):
        warnings.append("Antigravity SessionStart hook is not installed. Run `dcp hook install`.")

    codex = hooks["codex"]
    if not codex.get("installed"):
        warnings.append("Codex CLI SessionStart hook is not installed. Run `dcp hook install`.")
    else:
        trust = codex.get("codex_trust") or {}
        if not trust.get("trusted"):
            warnings.append(
                f"Codex CLI SessionStart hook ({trust.get('state_key')}) is not trusted yet. "
                "Start interactive `codex` once to approve it."
            )

    for host in supported_hosts:
        h = hooks.get(host) or {}
        if not h.get("installed"):
            continue
        if "covers_compact" in h and not h.get("covers_compact"):
            warnings.append(
                f"{host} SessionStart matcher ({h.get('matcher')}) does not include 'compact'. "
                f"Run `dcp hook install --hosts {host}`."
            )
        if not (h.get("task_watch") or {}).get("installed"):
            warnings.append(f"{host} task-watch hook is missing. Run `dcp hook install --hosts {host}`.")
        for key, label in (("subagent_start", "SubagentStart"), ("post_compact", "PostCompact"), ("guard_watch", "UserPromptSubmit")):
            slot = h.get(key)
            if isinstance(slot, dict) and not slot.get("installed"):
                warnings.append(f"{host} {label} guard hook is missing. Run `dcp hook install --hosts {host}`.")

    for key, label in (
        ("task_watch", "PreToolUse"),
        ("subagent_start", "SubagentStart"),
        ("post_compact", "PostCompact"),
        ("guard_watch", "UserPromptSubmit"),
    ):
        slot = codex.get(key)
        if isinstance(slot, dict) and slot.get("installed"):
            trust = slot.get("codex_trust") or {}
            if not trust.get("trusted"):
                warnings.append(
                    f"Codex CLI {label} hook ({trust.get('state_key')}) is not trusted yet. "
                    f"Approve the {label} hook in interactive Codex."
                )
    return warnings


# ---------------------------------------------------------------------------
# Session guard state, compaction watermark & runtime fingerprint re-injection
# ---------------------------------------------------------------------------


def resolve_guard_event_name(payload: dict[str, Any], default: str = "SessionStart") -> str:
    raw = str(payload.get("hook_event_name") or payload.get("hookEventName") or "").strip()
    return raw if raw in _GUARD_EVENT_NAMES else default


def resolve_session_guard_key(
    payload: dict[str, Any],
    *,
    host: str | None = None,
    event_name: str | None = None,
) -> str | None:
    """Resolve a stable per-session (and per-subagent) key without importing heavy modules."""
    sid = ""
    for field in ("session_id", "conversationId", "thread_id"):
        val = payload.get(field)
        if isinstance(val, str) and val.strip():
            sid = val.strip()
            break
    agent_str = ""
    for field in ("agent_id", "subagent_id"):
        val = payload.get(field)
        if isinstance(val, str) and val.strip():
            agent_str = val.strip()
            break
    eff_event = event_name or resolve_guard_event_name(payload)
    if eff_event == "SubagentStart" or (agent_str and agent_str != sid):
        if sid and agent_str:
            return f"{sid}__sub_{agent_str}"
        if agent_str:
            return f"sub_{agent_str}"
    return sid or None


def guard_content_fingerprint(
    findings: list[dict[str, Any]],
    snapshots: dict[str, tuple[str, dict[str, tuple[bytes, str]]]],
) -> str:
    """Hash only authoritative guard file contents that are stale/missing in the workspace."""
    items: list[tuple[str, str, str, str]] = []
    for finding in findings:
        pid = str(finding.get("project_id") or "")
        snap = snapshots.get(pid)
        canon_files = snap[1] if snap else {}
        root = str(finding.get("root") or "")
        for kind in ("missing_files", "stale_files"):
            for rel in sorted(finding.get(kind) or ()):
                canon_hash = canon_files[rel][1] if rel in canon_files else ""
                items.append((pid, root, f"{kind}:{rel}", canon_hash))
        if finding.get("broken_git"):
            items.append((pid, root, "broken_git", "1"))
    if not items:
        return ""
    raw = json.dumps(sorted(set(items)), separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _transcript_size(transcript_path: Any) -> int | None:
    if not isinstance(transcript_path, str) or not transcript_path.strip():
        return None
    try:
        st = Path(transcript_path).expanduser().stat()
        return int(st.st_size)
    except OSError:
        return None


def scan_transcript_for_compaction(
    transcript_path: Any,
    prev_offset: int | None,
) -> tuple[bool, int | None]:
    """Bounded, O(delta) scan of newly appended transcript bytes for compaction records."""
    if not isinstance(transcript_path, str) or not transcript_path.strip():
        return False, prev_offset
    path = Path(transcript_path).expanduser()
    try:
        size = int(path.stat().st_size)
    except OSError:
        return False, prev_offset

    if prev_offset is None or prev_offset < 0:
        return False, size
    if size == prev_offset:
        return False, size

    start = 0 if size < prev_offset else prev_offset
    truncated_head = False
    if size - start > _TRANSCRIPT_SCAN_BUDGET_BYTES:
        start = size - _TRANSCRIPT_SCAN_BUDGET_BYTES
        truncated_head = True

    def _line_is_compaction(raw_line: bytes) -> bool:
        if b"compacted" not in raw_line:
            return False
        try:
            obj = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return False
        return isinstance(obj, dict) and obj.get("type") in _COMPACTION_TYPES

    found = False
    try:
        with path.open("rb") as fh:
            fh.seek(start)
            if truncated_head:
                while fh.tell() < size:
                    skipped = fh.readline(_TRANSCRIPT_CHUNK_BYTES)
                    if not skipped or skipped.endswith(b"\n"):
                        break
            remaining = max(0, size - fh.tell())
            carry = b""
            while remaining > 0:
                chunk = fh.read(min(_TRANSCRIPT_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                buf = carry + chunk
                lines = buf.split(b"\n")
                carry = lines.pop()
                if len(carry) > 2 * 1024 * 1024:
                    carry = b""
                if any(_line_is_compaction(raw_line) for raw_line in lines):
                    found = True
                    break
            if not found and carry and _line_is_compaction(carry):
                found = True
    except OSError:
        return False, prev_offset
    return found, size


def prune_stale_session_files(
    sessions_dir: Path | None = None,
    *,
    max_age_seconds: float = _SESSION_STATE_TTL_SECONDS,
    max_entries: int | None = None,
    now: float | None = None,
) -> dict[str, int]:
    """Remove expired `.json` session files under non-blocking flock while preserving `.lock` anchors."""
    import stat

    target_dir = sessions_dir if sessions_dir is not None else _sessions_dir()
    if not target_dir.is_dir():
        return {"removed_files": 0, "skipped_locked": 0, "skipped_fresh": 0}
    cur_now = time.time() if now is None else float(now)
    cutoff = cur_now - max(0.0, float(max_age_seconds))
    removed = skipped_locked = skipped_fresh = checked = 0
    try:
        entries = target_dir.iterdir() if max_entries is not None else sorted(target_dir.iterdir())
    except OSError:
        return {"removed_files": 0, "skipped_locked": 0, "skipped_fresh": 0}
    for child in entries:
        if max_entries is not None and checked >= max_entries:
            break
        checked += 1
        if child.suffix != ".json" or child.is_symlink() or not child.is_file():
            continue
        try:
            if child.stat().st_mtime >= cutoff:
                skipped_fresh += 1
                continue
        except OSError:
            continue
        lock_path = child.with_suffix(".lock")
        try:
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        except OSError:
            skipped_locked += 1
            continue
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                skipped_locked += 1
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                skipped_locked += 1
                continue
            try:
                if child.stat().st_mtime >= cutoff:
                    skipped_fresh += 1
                    continue
                child.unlink(missing_ok=True)
                removed += 1
            except FileNotFoundError:
                continue
            except OSError:
                skipped_locked += 1
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            os.close(fd)
    return {"removed_files": removed, "skipped_locked": skipped_locked, "skipped_fresh": skipped_fresh}


def _prune_old_session_files(sessions_dir: Path, now: float) -> None:
    prune_stale_session_files(sessions_dir, max_entries=64, now=now)


def _session_path(session_key: str) -> Path:
    return _sessions_dir() / f"{_safe_key(session_key)}.json"


def record_session_guard_injection(
    payload: dict[str, Any],
    fingerprint: str,
    *,
    host: str | None = None,
    event_name: str | None = None,
    now: float | None = None,
) -> None:
    """Record a delivered SessionStart/SubagentStart guard snapshot so runtime watches stay idempotent."""
    eff_event = event_name or resolve_guard_event_name(payload)
    session_key = resolve_session_guard_key(payload, host=host, event_name=eff_event)
    if not session_key:
        return
    ts = time.time() if now is None else float(now)
    t_size = _transcript_size(payload.get("transcript_path"))
    path = _session_path(session_key)
    try:
        with _file_lock(path.with_suffix(".lock")):
            state = _read_json_dict(path)
            compact_epoch = int(state.get("compact_epoch") or 0)
            injected_epoch = int(state.get("injected_compact_epoch") or 0)
            if str(payload.get("source") or "").strip().lower() == "compact":
                compact_epoch = max(compact_epoch, injected_epoch + 1)
            state.update(
                {
                    "session_key": session_key,
                    "compact_epoch": compact_epoch,
                    "injected_compact_epoch": compact_epoch,
                    "injected_guard_fingerprint": fingerprint,
                    "last_checked_at": ts,
                    "last_injected_at": ts,
                    "updated_at": _utc_iso(ts),
                }
            )
            if t_size is not None:
                state["transcript_offset"] = t_size
            _atomic_write_json(path, state)
        _prune_old_session_files(path.parent, ts)
    except OSError:
        pass


def record_post_compact(
    payload: dict[str, Any],
    *,
    host: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Bump compaction epoch on PostCompact so the next hook immediately re-injects stale guard files."""
    session_key = resolve_session_guard_key(payload, host=host, event_name="PostCompact")
    if not session_key:
        return {}
    ts = time.time() if now is None else float(now)
    t_size = _transcript_size(payload.get("transcript_path"))
    path = _session_path(session_key)
    try:
        with _file_lock(path.with_suffix(".lock")):
            state = _read_json_dict(path)
            compact_epoch = int(state.get("compact_epoch") or 0) + 1
            state.update(
                {
                    "session_key": session_key,
                    "compact_epoch": compact_epoch,
                    "last_compact_at": ts,
                    "last_compact_trigger": str(payload.get("trigger") or ""),
                    "updated_at": _utc_iso(ts),
                }
            )
            if t_size is not None:
                state["transcript_offset"] = t_size
            _atomic_write_json(path, state)
    except OSError:
        pass
    return {}


def _markdown_fence(text: str) -> str:
    """Return a backtick fence strictly longer than any backtick run in text (at least 3)."""
    longest = 0
    run = 0
    for ch in text:
        if ch == "`":
            run += 1
            if run > longest:
                longest = run
        else:
            run = 0
    return "`" * max(3, longest + 1)


def _is_mirror_still_dirty(mirror_repo_path: str) -> bool | None:
    """Verify whether the primary mirror checkout is still dirty; None if path is not a local git repo."""
    if not mirror_repo_path:
        return None
    mirror_dir = Path(mirror_repo_path)
    if not mirror_dir.is_dir() or not (mirror_dir / ".git").exists():
        return None
    import subprocess

    try:
        proc = subprocess.run(
            ["git", "-C", str(mirror_dir), "status", "--porcelain"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return bool(proc.stdout.strip())


def build_session_start_message(
    findings: list[dict[str, Any]],
    snapshots: dict[str, tuple[str, dict[str, tuple[bytes, str]]]],
) -> str | None:
    sections: list[str] = []
    by_project: dict[str, list[dict[str, Any]]] = {}
    for item in findings:
        by_project.setdefault(item["project_id"], []).append(item)

    for pid, items in by_project.items():
        canon_sha, canon_files = snapshots[pid]
        short_canon = canon_sha[:9]
        canonical_ref = items[0]["canonical_ref"]
        mirror_repo_path = items[0]["mirror_repo_path"]

        issues: list[str] = []
        files_to_embed: list[str] = []
        for item in items:
            reasons: list[str] = []
            for rel in item["missing_files"]:
                reasons.append(f"缺少 {rel}")
                if rel not in files_to_embed:
                    files_to_embed.append(rel)
            for rel in item["stale_files"]:
                reasons.append(f"{rel} 与最新 {canonical_ref} 不一致（已过期）")
                if rel not in files_to_embed:
                    files_to_embed.append(rel)
            if item["broken_git"]:
                reasons.append(".git 工作区指针已损坏或不是有效仓库")
            elif (
                item["behind_count"] is not None
                and item["behind_count"] >= item["behind_warn_commits"]
            ):
                reasons.append(
                    f"当前 HEAD ({item['ws_head'][:9]}) 落后 {canonical_ref} ({short_canon}) "
                    f"{item['behind_count']} 个提交"
                )
            if reasons:
                issues.append(f"- `{item['root']}`：{'；'.join(reasons)}")

        sync_state = load_mirror_sync_status(pid)
        has_dirty_streak = (
            sync_state.get("status") == "skipped_dirty"
            or int(sync_state.get("consecutive_dirty_skips") or 0) > 0
            or (
                isinstance(sync_state.get("dirty_since_epoch"), (int, float))
                and float(sync_state["dirty_since_epoch"]) > 0
            )
        )
        if has_dirty_streak:
            still_dirty = _is_mirror_still_dirty(mirror_repo_path)
            if still_dirty is not False:
                mirror_item = next((i for i in items if i["root"] == mirror_repo_path), None)
                mirror_behind = mirror_item.get("behind_count") if mirror_item is not None else None
                stall = evaluate_mirror_dirty_stall(
                    {
                        "project_id": pid,
                        "clean": False,
                        "behind_count": mirror_behind,
                        "behind_warn_commits": (
                            mirror_item.get("behind_warn_commits")
                            if mirror_item is not None
                            else items[0].get("behind_warn_commits")
                        ),
                        "stale_guard_files": mirror_item.get("stale_files") if mirror_item is not None else (),
                        "missing_guard_files": mirror_item.get("missing_files") if mirror_item is not None else (),
                    },
                    sync_state,
                )
                if dirty_notice := format_dirty_mirror_notice(
                    mirror_repo_path, stall, behind_count=mirror_behind
                ):
                    issues.append(dirty_notice)

        if not issues:
            continue

        lines = [
            f"[DCP 工作区新鲜度校验告警 · {pid} · {canonical_ref} @ {short_canon}]",
            "检测到当前会话工作区存在过时或异常状态：",
            *issues,
            "",
            "请遵守以下防护要求：",
            f"1. 查阅最新源码或确认项目进度时，以 `{canonical_ref}`（及本地主镜像 `{mirror_repo_path}`）为准，切勿信赖当前过时工作区中的历史代码或旧版规约。",
            f"2. 发起新的代码修改任务前，优先通过 `dcp task claim --id <TASK_ID> --harness <HARNESS> --worktree --author-model <MODEL>` 从最新 `{canonical_ref}` 创建并绑定隔离 worktree（无任务临时排查可用 `dcp worktree create <name>`），合入后即清理。",
        ]
        for rel in files_to_embed:
            if rel in canon_files:
                latest_text = canon_files[rel][0].decode("utf-8", errors="replace").strip()
                fence = _markdown_fence(latest_text)
                lines.extend(
                    [
                        "",
                        f"### 最新权威 {rel}（{canonical_ref} @ {short_canon}，优先覆盖工作区旧版）",
                        f"{fence}markdown",
                        latest_text,
                        fence,
                    ]
                )
        sections.append("\n".join(lines))

    return "\n\n".join(sections) if sections else None


def evaluate_guard_watch_message(
    payload: dict[str, Any],
    *,
    host: str | None = None,
    event_name: str | None = None,
    mirrors_path: Path | None = None,
    cwd_fallback: Path | None = None,
    cache_seconds: float = DEFAULT_GUARD_WATCH_CACHE_SECONDS,
    now: float | None = None,
) -> str | None:
    """Zero-network runtime guard freshness check for PreToolUse and UserPromptSubmit.

    Re-injects authoritative guard files once whenever:
    1. Context compaction occurred since the last guard delivery (via PostCompact epoch or
       bounded transcript delta scan), OR
    2. Canonical authoritative guard_files changed mid-session (or were never injected yet)
       while the local workspace copy is stale or missing.
    """
    from .workspace_guard import inspect_workspace_freshness

    ts = time.time() if now is None else float(now)
    eff_event = event_name or resolve_guard_event_name(payload, default="PreToolUse")
    session_key = resolve_session_guard_key(payload, host=host, event_name=eff_event)
    state_path = _session_path(session_key) if session_key else None
    state = _read_json_dict(state_path) if state_path else {}

    compact_epoch = int(state.get("compact_epoch") or 0)
    injected_epoch = int(state.get("injected_compact_epoch") or 0)
    last_checked = state.get("last_checked_at")
    pending_compact = compact_epoch > injected_epoch

    if (
        session_key
        and eff_event != "UserPromptSubmit"
        and not pending_compact
        and cache_seconds > 0
        and isinstance(last_checked, (int, float))
        and 0 <= ts - float(last_checked) < cache_seconds
    ):
        return None

    inspected = inspect_workspace_freshness(payload, mirrors_path=mirrors_path, cwd_fallback=cwd_fallback)
    if inspected is None:
        return None
    findings, snapshots = inspected

    prev_offset = state.get("transcript_offset")
    prev_offset_int = int(prev_offset) if isinstance(prev_offset, int) else None
    compacted_in_transcript, new_offset = scan_transcript_for_compaction(
        payload.get("transcript_path"), prev_offset_int
    )
    if compacted_in_transcript:
        compact_epoch = max(compact_epoch, injected_epoch) + 1
        pending_compact = True

    fp = guard_content_fingerprint(findings, snapshots)
    injected_fp = str(state.get("injected_guard_fingerprint") or "")
    needs_inject = bool(fp) and (pending_compact or fp != injected_fp)

    message: str | None = None
    if needs_inject:
        body = build_session_start_message(findings, snapshots)
        if body:
            reason = (
                "检测到上下文已压缩，为防止工作区旧版规约覆盖主干权威指令，现重新注入最新权威内容："
                if pending_compact
                else "检测到主干权威规约较本会话上次校验已更新，现同步最新权威内容："
            )
            message = f"{reason}\n\n{body}"

    if state_path is not None:
        try:
            with _file_lock(state_path.with_suffix(".lock")):
                cur = _read_json_dict(state_path)
                disk_epoch = int(cur.get("compact_epoch") or 0)
                cur_epoch = max(disk_epoch, compact_epoch)
                cur["session_key"] = session_key
                cur["compact_epoch"] = cur_epoch
                cur["last_checked_at"] = ts
                cur["updated_at"] = _utc_iso(ts)
                if new_offset is not None and (disk_epoch <= compact_epoch or cur.get("transcript_offset") is None):
                    cur["transcript_offset"] = new_offset
                prev_injected = int(cur.get("injected_compact_epoch") or 0)
                if not fp:
                    cur["injected_guard_fingerprint"] = ""
                    cur["injected_compact_epoch"] = max(prev_injected, compact_epoch)
                elif message:
                    cur["injected_guard_fingerprint"] = fp
                    cur["injected_compact_epoch"] = max(prev_injected, compact_epoch)
                    cur["last_injected_at"] = ts
                _atomic_write_json(state_path, cur)
        except OSError:
            pass

    return message


def evaluate_guard_watch(
    payload: dict[str, Any],
    *,
    host: str | None = None,
    mirrors_path: Path | None = None,
    cwd_fallback: Path | None = None,
    cache_seconds: float = DEFAULT_GUARD_WATCH_CACHE_SECONDS,
    now: float | None = None,
) -> dict[str, Any]:
    event_name = resolve_guard_event_name(payload, default="UserPromptSubmit")
    msg = evaluate_guard_watch_message(
        payload,
        host=host,
        event_name=event_name,
        mirrors_path=mirrors_path,
        cwd_fallback=cwd_fallback,
        cache_seconds=cache_seconds,
        now=now,
    )
    if not msg:
        return {}
    from ..harnesses.registry import hook_host

    return hook_host(host, payload).hooks.format_guard(event_name, msg)


def _read_stdin_json(stdin_text: str | None) -> dict[str, Any] | None:
    raw = (
        stdin_text.strip()
        if stdin_text is not None
        else ("" if sys.stdin.isatty() else sys.stdin.read().strip())
    )
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def run_post_compact_cli(argv: list[str], *, stdin_text: str | None = None) -> int:
    """Fast-path CLI handler for `dcp hook post-compact` (always fail-open, exit 0)."""
    try:
        host: str | None = None
        i = 0
        while i < len(argv):
            tok = argv[i]
            if tok in ("-h", "--help"):
                print("usage: dcp hook post-compact [--host HARNESS]")
                return 0
            if tok == "--host" and i + 1 < len(argv):
                host = argv[i + 1].strip().lower()
                i += 2
                continue
            if tok.startswith("--host="):
                host = tok.split("=", 1)[1].strip().lower()
                i += 1
                continue
            i += 1
        payload = _read_stdin_json(stdin_text)
        if payload is None:
            print("{}")
            return 0
        out = record_post_compact(payload, host=host)
        print(json.dumps(out, ensure_ascii=False))
        return 0
    except Exception:
        print("{}")
        return 0


def run_guard_watch_cli(argv: list[str], *, stdin_text: str | None = None) -> int:
    """Fast-path CLI handler for `dcp hook guard-watch` (zero-network, always fail-open, exit 0)."""
    try:
        host: str | None = None
        mirrors_file: Path | None = None
        cache_seconds = DEFAULT_GUARD_WATCH_CACHE_SECONDS
        i = 0
        while i < len(argv):
            tok = argv[i]
            if tok in ("-h", "--help"):
                print("usage: dcp hook guard-watch [--host HARNESS] [--mirrors-file PATH] [--cache-seconds N]")
                return 0
            if tok == "--host" and i + 1 < len(argv):
                host = argv[i + 1].strip().lower()
                i += 2
                continue
            if tok.startswith("--host="):
                host = tok.split("=", 1)[1].strip().lower()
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
            if tok == "--cache-seconds" and i + 1 < len(argv):
                cache_seconds = max(0.0, float(argv[i + 1]))
                i += 2
                continue
            if tok.startswith("--cache-seconds="):
                cache_seconds = max(0.0, float(tok.split("=", 1)[1]))
                i += 1
                continue
            i += 1
        payload = _read_stdin_json(stdin_text)
        if payload is None:
            print("{}")
            return 0
        out = evaluate_guard_watch(payload, host=host, mirrors_path=mirrors_file, cache_seconds=cache_seconds)
        print(json.dumps(out, ensure_ascii=False))
        return 0
    except Exception:
        print("{}")
        return 0
