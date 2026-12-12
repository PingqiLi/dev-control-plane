"""Fenced exact-head CAS merge executor with durable merge_intents and crash recovery.

Fixes all v2 adversarial findings:
- Validates `target_branch` with `check_branch_name` (no ref traversal).
- Refuses to mutate a branch currently checked out in a non-bare working tree (prevents corruption).
- Supplies deterministic `-c user.name=DCP -c user.email=dcp@local` for `commit-tree`.
- Persists durable `merge_intents` BEFORE `git update-ref` and supports crash-recovery reconciliation.
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
import os
import re
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection
from typing import Any

from ..core.db import StateDB
from ..core.projects import project_repo_targets as _extract_project_repo_targets
from ..core.tasks import TaskBoard
from ..core.errors import ConflictError, NotFoundError, StaleClaimError, ValidationError
from ..core.schema import check_branch_name, check_git_sha
from ..executors.workspace import git_diff_paths

_LOG = logging.getLogger(__name__)
DEFAULT_STAGING_REF_MAX_AGE_SECONDS: float = 14 * 86400.0
_STAGING_REF_PREFIX = "refs/staging/"
_BRANCH_MERGE_LOCKS_GUARD = threading.Lock()
_BRANCH_MERGE_LOCKS: dict[tuple[str, str], threading.Lock] = {}
MAX_COMMIT_SUBJECT_CHARS: int = 200
MAX_COMMIT_BODY_CHARS: int = 16_384
MAX_EXPLICIT_COMMIT_MESSAGE_BYTES: int = 65_536
MAX_SQUASH_COMMIT_LIST: int = 20
_NOISE_SUBJECT_RE = re.compile(
    r"^(?:wip|fixup!?|squash!?|tmp|temp|test|checkpoint|autosave|save|minor|update|changes|"
    r"merge\s+[0-9a-f]{7,40}\s+into\s+\S+)\b[\s.:;,-]*$",
    re.IGNORECASE,
)
_TRAILER_LINE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*:\s+\S")


@contextlib.contextmanager
def branch_merge_lock(project_id: str, target_branch: str, repo_path: str | None = None) -> Iterator[None]:
    """Process + cross-process flock mutex serializing canonical target-branch Git mutations."""
    key = (project_id, target_branch)
    with _BRANCH_MERGE_LOCKS_GUARD:
        lock = _BRANCH_MERGE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _BRANCH_MERGE_LOCKS[key] = lock
    with lock:
        lock_fh = None
        try:
            if repo_path:
                rp = Path(repo_path)
                if rp.is_dir():
                    lock_dir = rp / ".git" if (rp / ".git").is_dir() else rp
                    safe_br = re.sub(r"[^A-Za-z0-9_.-]+", "_", target_branch)[:80] or "main"
                    lock_file = lock_dir / f".dcp-merge-{safe_br}.lock"
                    lock_fh = lock_file.open("a+b")
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            if lock_fh is not None:
                try:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                finally:
                    lock_fh.close()


@dataclass(frozen=True)
class MergeResult:
    merged: bool
    intent_id: str
    target_branch: str
    old_base_sha: str
    new_head_sha: str
    strategy: str
    reason: str


def _git(repo: Path, *args: str, timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _git_stdin(
    repo: Path,
    *args: str,
    stdin_text: str,
    timeout: float = 60.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _normalize_single_line(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"[\r\n]+", " ", text).strip()


def _truncate_text(text: str, max_chars: int, *, suffix: str = "...") -> str:
    if len(text) <= max_chars:
        return text
    if max_chars <= len(suffix):
        return text[:max_chars]
    return text[: max_chars - len(suffix)].rstrip() + suffix


def _contains_task_id(text: str, task_id: str) -> bool:
    pattern = rf"(?<![A-Za-z0-9_-]){re.escape(task_id)}(?![A-Za-z0-9_-])"
    return re.search(pattern, text, re.IGNORECASE) is not None


def _is_meaningful_subject(subject: str) -> bool:
    clean = _normalize_single_line(subject)
    return bool(clean) and _NOISE_SUBJECT_RE.match(clean) is None


def _format_subject(raw_subject: str, *, task_id: str | None = None) -> str:
    subject = _normalize_single_line(raw_subject)
    clean_tid = _normalize_single_line(task_id)
    if clean_tid and not _contains_task_id(subject, clean_tid):
        suffix = f" ({clean_tid})"
        max_base = max(16, MAX_COMMIT_SUBJECT_CHARS - len(suffix))
        subject = _truncate_text(subject, max_base) + suffix
        return subject
    return _truncate_text(subject, MAX_COMMIT_SUBJECT_CHARS)


def _norm_compare(text: str, task_id: str | None = None) -> str:
    cleaned = _normalize_single_line(text)
    if task_id:
        cleaned = re.sub(
            rf"(?<![A-Za-z0-9_-]){re.escape(task_id)}(?![A-Za-z0-9_-])",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )
    return re.sub(r"[\W_]+", "", cleaned).casefold()


def _parse_commit_records(raw: str) -> list[tuple[str, str, str]]:
    records: list[tuple[str, str, str]] = []
    for entry in raw.split("\x1e"):
        if not entry.strip():
            continue
        parts = entry.split("\x1f", 2)
        if len(parts) < 2:
            continue
        sha = parts[0].strip()
        subject = _normalize_single_line(parts[1])
        body = (parts[2] if len(parts) > 2 else "").replace("\r\n", "\n").replace("\r", "\n").strip()
        if sha:
            records.append((sha, subject, body))
    return records


def _read_source_commits(
    repo: Path,
    *,
    old_base: str,
    source_commit: str,
) -> tuple[list[tuple[str, str, str]], int]:
    """Return `(commits, total_count)` for `old_base..source_commit` (oldest first among latest bounded window)."""
    try:
        proc = _git(
            repo,
            "log",
            "--no-merges",
            f"--max-count={MAX_SQUASH_COMMIT_LIST + 1}",
            "--format=%H%x1f%s%x1f%b%x1e",
            f"{old_base}..{source_commit}",
            timeout=15.0,
        )
    except Exception:
        return [], 0

    commits = _parse_commit_records(proc.stdout) if proc.returncode == 0 else []
    total_count = len(commits)
    if total_count > MAX_SQUASH_COMMIT_LIST:
        commits = commits[:MAX_SQUASH_COMMIT_LIST]
        try:
            cnt = _git(repo, "rev-list", "--count", "--no-merges", f"{old_base}..{source_commit}", timeout=15.0)
            if cnt.returncode == 0 and cnt.stdout.strip().isdigit():
                total_count = max(total_count, int(cnt.stdout.strip()))
        except Exception:
            pass

    if commits:
        commits.reverse()
        return commits, total_count

    # Fallback: read the source commit itself (e.g. merge-only chain or synthetic commit).
    try:
        show = _git(
            repo,
            "show",
            "-s",
            "--format=%H%x1f%s%x1f%b%x1e",
            source_commit,
            timeout=15.0,
        )
    except Exception:
        return [], 0
    if show.returncode != 0:
        return [], 0
    fallback = _parse_commit_records(show.stdout)
    return fallback, len(fallback)


def _append_trailers(message: str, trailers: list[tuple[str, str]]) -> str:
    clean_msg = message.replace("\r\n", "\n").replace("\r", "\n").rstrip()
    missing: list[str] = []
    for key, val in trailers:
        clean_val = _normalize_single_line(val)
        if not clean_val:
            continue
        if re.search(rf"(?mi)^{re.escape(key)}:\s*", clean_msg):
            continue
        missing.append(f"{key}: {clean_val}")
    if not missing:
        return clean_msg + "\n"
    paragraphs = [p for p in clean_msg.split("\n\n") if p.strip()]
    last_lines = paragraphs[-1].splitlines() if paragraphs else []
    last_is_trailer_block = bool(last_lines) and all(_TRAILER_LINE_RE.match(line) for line in last_lines)
    sep = "\n" if last_is_trailer_block else "\n\n"
    return f"{clean_msg}{sep}" + "\n".join(missing) + "\n"


def compose_merge_commit_message(
    repo_path: Path,
    *,
    old_base: str,
    source_commit: str,
    target_branch: str,
    intent_id: str,
    commit_message: str | None = None,
    task_id: str | None = None,
    task_title: str | None = None,
) -> str:
    """Synthesize a semantic squash/merge commit message with structured DCP trailers."""
    clean_tid = _normalize_single_line(task_id) or None
    clean_task_title = _normalize_single_line(task_title) or None
    trailers: list[tuple[str, str]] = []
    if clean_tid:
        trailers.append(("DCP-Task", clean_tid))
    trailers.append(("DCP-Source-Commit", source_commit))
    trailers.append(("DCP-Merge-Intent", intent_id))

    if commit_message is not None and commit_message.strip():
        explicit = commit_message.replace("\r\n", "\n").replace("\r", "\n").strip()
        if len(explicit.encode("utf-8")) > MAX_EXPLICIT_COMMIT_MESSAGE_BYTES:
            explicit = explicit.encode("utf-8")[:MAX_EXPLICIT_COMMIT_MESSAGE_BYTES].decode("utf-8", errors="ignore").rstrip()
            explicit = f"{explicit}\n\n... (truncated)"
        return _append_trailers(explicit, trailers)

    commits, total_count = _read_source_commits(repo_path, old_base=old_base, source_commit=source_commit)
    fallback_subject = f"Merge {source_commit[:12]} into {target_branch}"
    body_sections: list[str] = []

    if len(commits) == 1 and total_count <= 1:
        _sha, src_subj, src_body = commits[0]
        if _is_meaningful_subject(src_subj):
            subject = _format_subject(src_subj, task_id=clean_tid)
            if src_body:
                body_sections.append(src_body)
            if clean_task_title:
                norm_task = _norm_compare(clean_task_title, clean_tid)
                norm_subj = _norm_compare(src_subj, clean_tid)
                if norm_task and norm_task != norm_subj and norm_task not in norm_subj:
                    task_line = f"Task: {clean_tid} — {clean_task_title}" if clean_tid else f"Task: {clean_task_title}"
                    body_sections.append(task_line)
        elif clean_task_title:
            subject = _format_subject(clean_task_title, task_id=clean_tid)
            if src_subj:
                body_sections.append(f"Original commit subject: {src_subj}")
            if src_body:
                body_sections.append(src_body)
        elif src_subj:
            subject = _format_subject(src_subj, task_id=clean_tid)
            if src_body:
                body_sections.append(src_body)
        else:
            subject = _format_subject(fallback_subject, task_id=clean_tid)
            if src_body:
                body_sections.append(src_body)
    elif len(commits) >= 2:
        chosen_base = clean_task_title
        if not chosen_base:
            chosen_base = next((s for _sha, s, _b in commits if _is_meaningful_subject(s)), None)
        if not chosen_base:
            chosen_base = next((s for _sha, s, _b in reversed(commits) if s), None)
        subject = _format_subject(chosen_base or fallback_subject, task_id=clean_tid)

        lines: list[str] = ["Commits:"]
        remaining = total_count - len(commits)
        if remaining > 0:
            lines.append(f"- ... ({remaining} earlier commit(s) omitted)")
        for sha, subj, body in commits:
            label = subj or "(no commit subject)"
            lines.append(f"- {sha[:8]} {label}")
            if body:
                for bline in body.splitlines():
                    lines.append(f"  {bline}" if bline.strip() else "")
        body_sections.append("\n".join(lines).rstrip())
    else:
        subject = _format_subject(clean_task_title or fallback_subject, task_id=clean_tid)

    body = "\n\n".join(part.strip() for part in body_sections if part.strip())
    if body and len(body) > MAX_COMMIT_BODY_CHARS:
        body = _truncate_text(body, MAX_COMMIT_BODY_CHARS, suffix="\n... (truncated)")

    base_msg = f"{subject}\n\n{body}" if body else subject
    return _append_trailers(base_msg, trailers)


def is_bare_git_repo(repo_path: Path) -> bool:
    """Return True iff `repo_path` is an existing bare Git repository directory."""
    repo = Path(repo_path)
    if not repo.is_dir():
        return False
    try:
        proc = _git(repo, "rev-parse", "--is-bare-repository", timeout=10.0)
        return proc.returncode == 0 and proc.stdout.strip() == "true"
    except Exception:
        return False


def delete_merged_staging_refs(
    repo_path: Path,
    *,
    commits: Iterable[str] = (),
    target_branch: str | None = None,
) -> list[str]:
    """Best-effort CAS-delete `refs/staging/*` refs pointing to merged commits.

    When `target_branch` is omitted (the merge hot-path default), performs only exact
    O(1) OID membership matching against `commits` with zero `git merge-base` calls.
    Never raises: ref cleanup failures are logged and ignored so a completed merge
    is never turned into a failure.
    """
    repo = Path(repo_path)
    if not repo.is_dir():
        return []
    target_commits = {str(c).strip() for c in commits if str(c).strip()}
    target_ref: str | None = None
    if target_branch:
        try:
            check_branch_name(target_branch, "target_branch")
            cand = f"refs/heads/{target_branch}"
            if _git(repo, "rev-parse", "--verify", cand, timeout=10.0).returncode == 0:
                target_ref = cand
        except Exception:
            target_ref = None
    if not target_commits and target_ref is None:
        return []

    deleted: list[str] = []
    try:
        proc = _git(
            repo,
            "for-each-ref",
            "--format=%(refname)%09%(objectname)",
            "refs/staging",
            timeout=15.0,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        for line in proc.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            refname, oid = parts[0].strip(), parts[1].strip()
            if not refname.startswith(_STAGING_REF_PREFIX) or not oid:
                continue
            should_delete = oid in target_commits
            if not should_delete and target_ref is not None:
                anc = _git(repo, "merge-base", "--is-ancestor", oid, target_ref, timeout=10.0)
                should_delete = anc.returncode == 0
            if not should_delete:
                continue
            upd = _git(repo, "update-ref", "-d", refname, oid, timeout=10.0)
            if upd.returncode == 0:
                deleted.append(refname)
            else:
                _LOG.debug("skipped deleting staging ref %s in %s: %s", refname, repo, upd.stderr.strip())
    except Exception:
        _LOG.warning("best-effort staging ref cleanup failed in %s", repo, exc_info=True)
    return deleted


def prune_bare_repo_staging_refs(
    bare_repo: Path,
    *,
    target_branch: str = "main",
    older_than_seconds: float = DEFAULT_STAGING_REF_MAX_AGE_SECONDS,
    run_gc: bool = True,
    now: float | None = None,
    active_oids: Iterable[str] | None = None,
    ref_observed_at: dict[tuple[str, str], float] | None = None,
) -> dict[str, Any]:
    """Prune merged or control-plane-aged `refs/staging/*` refs in a bare repo and run `git gc --auto`.

    Safety rules:
    - Always deletes any `refs/staging/*` ref whose commit is already an ancestor of
      `refs/heads/<target_branch>`.
    - Never deletes unmerged `refs/staging/*` refs solely by Git commit `committerdate`
      (which would wrongly delete newly pushed cherry-picked/rebased commits with old
      commit timestamps before `dcp land` runs).
    - When `ref_observed_at` is provided, tracks control-plane first-seen timestamps per
      `(refname, oid)` and expires an unmerged ref only if its OID is NOT in `active_oids`
      AND `(now_ts - first_seen_ts) > older_than_seconds`.
    - Uses CAS `git update-ref -d <ref> <oid>` so concurrent pushes to the same staging
      ref are never lost.
    """
    check_branch_name(target_branch, "target_branch")
    repo = Path(bare_repo)
    if not repo.is_dir():
        return {
            "repo": str(repo),
            "target_branch": target_branch,
            "skipped": True,
            "reason": "not_found",
            "deleted": [],
            "deleted_merged": 0,
            "deleted_expired": 0,
            "kept": 0,
            "gc_ran": False,
        }

    git_check = _git(repo, "rev-parse", "--git-dir", timeout=10.0)
    if git_check.returncode != 0:
        return {
            "repo": str(repo),
            "target_branch": target_branch,
            "skipped": True,
            "reason": "not_a_git_repo",
            "deleted": [],
            "deleted_merged": 0,
            "deleted_expired": 0,
            "kept": 0,
            "gc_ran": False,
        }

    target_ref = f"refs/heads/{target_branch}"
    target_exists = _git(repo, "rev-parse", "--verify", target_ref, timeout=10.0).returncode == 0
    now_ts = time.time() if now is None else float(now)
    protected_oids = {str(o).strip() for o in (active_oids or ()) if str(o).strip()}

    deleted: list[str] = []
    deleted_merged = 0
    deleted_expired = 0
    kept = 0
    live_unmerged_keys: set[tuple[str, str]] = set()

    proc = _git(
        repo,
        "for-each-ref",
        "--format=%(refname)%09%(objectname)",
        "refs/staging",
        timeout=30.0,
    )
    if proc.returncode:
        raise RuntimeError(f"cannot enumerate staging refs: {proc.stderr.strip()}")
    if proc.stdout.strip():
        for line in proc.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            refname = parts[0].strip()
            oid = parts[1].strip()
            if not refname.startswith(_STAGING_REF_PREFIX) or not oid:
                continue

            reason: str | None = None
            if target_exists:
                anc = _git(repo, "merge-base", "--is-ancestor", oid, target_ref, timeout=15.0)
                if anc.returncode == 0:
                    reason = "merged"

            if reason is None and ref_observed_at is not None:
                key = (refname, oid)
                first_seen = ref_observed_at.setdefault(key, now_ts)
                if (
                    oid not in protected_oids
                    and older_than_seconds is not None
                    and older_than_seconds >= 0
                    and (now_ts - first_seen) > older_than_seconds
                ):
                    reason = "expired"

            if reason is None:
                kept += 1
                live_unmerged_keys.add((refname, oid))
                continue

            upd = _git(repo, "update-ref", "-d", refname, oid, timeout=15.0)
            if upd.returncode == 0:
                deleted.append(refname)
                if reason == "merged":
                    deleted_merged += 1
                else:
                    deleted_expired += 1
            else:
                kept += 1
                live_unmerged_keys.add((refname, oid))

    if ref_observed_at is not None:
        for stale_key in [k for k in ref_observed_at if k not in live_unmerged_keys]:
            ref_observed_at.pop(stale_key, None)

    gc_ran = False
    if run_gc:
        gc_proc = _git(repo, "gc", "--auto", timeout=120.0)
        gc_ran = gc_proc.returncode == 0
        if not gc_ran:
            _LOG.warning("git gc --auto failed in %s: %s", repo, gc_proc.stderr.strip())

    return {
        "repo": str(repo),
        "target_branch": target_branch,
        "skipped": False,
        "deleted": deleted,
        "deleted_merged": deleted_merged,
        "deleted_expired": deleted_expired,
        "kept": kept,
        "gc_ran": gc_ran,
    }


def prune_project_bare_repos(
    projects: Iterable[Any],
    *,
    older_than_seconds: float = DEFAULT_STAGING_REF_MAX_AGE_SECONDS,
    run_gc: bool = True,
    now: float | None = None,
    active_oids: Iterable[str] | None = None,
    ref_observed_at_by_repo: dict[str, dict[tuple[str, str], float]] | None = None,
) -> dict[str, Any]:
    """Prune merged/expired `refs/staging/*` and run `git gc --auto` across registered bare repos."""
    errors = []
    seen: set[Path] = set()
    reports: list[dict[str, Any]] = []
    refs_deleted = 0
    gc_runs = 0
    repos_scanned = 0

    for proj in projects:
        try:
            targets = _extract_project_repo_targets(proj)
        except Exception:
            _LOG.warning("failed to inspect repo paths for project %r", proj, exc_info=True)
            continue
        for repo_path, target_branch in targets:
            try:
                if not repo_path.is_dir():
                    continue
                resolved = repo_path.resolve()
                if resolved in seen:
                    continue
                seen.add(resolved)
                if not is_bare_git_repo(resolved):
                    continue
                repos_scanned += 1
                repo_observed = (
                    ref_observed_at_by_repo.setdefault(str(resolved), {})
                    if ref_observed_at_by_repo is not None
                    else None
                )
                rep = prune_bare_repo_staging_refs(
                    resolved,
                    target_branch=target_branch,
                    older_than_seconds=older_than_seconds,
                    run_gc=run_gc,
                    now=now,
                    active_oids=active_oids,
                    ref_observed_at=repo_observed,
                )
                deleted = rep.get("deleted") or []
                refs_deleted += len(deleted)
                if rep.get("gc_ran"):
                    gc_runs += 1
                elif run_gc and not rep.get("skipped"):
                    errors.append(f"git gc --auto failed in {resolved}")
                if deleted:
                    _LOG.info(
                        "pruned %d staging ref(s) in bare repo %s (merged=%d, expired=%d, gc=%s)",
                        len(deleted),
                        resolved,
                        rep.get("deleted_merged", 0),
                        rep.get("deleted_expired", 0),
                        rep.get("gc_ran", False),
                    )
                reports.append(rep)
            except Exception as exc:
                errors.append(f"{repo_path}: {exc}")
                _LOG.warning("bare-repo staging ref prune failed for %s", repo_path, exc_info=True)

    return {
        "errors": errors,
        "repos_scanned": repos_scanned,
        "refs_deleted": refs_deleted,
        "gc_runs": gc_runs,
        "reports": reports,
    }


def is_commit_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    proc = _git(repo, "merge-base", "--is-ancestor", ancestor, descendant)
    if proc.returncode not in (0, 1):
        raise ValidationError(f"cannot check commit ancestry: {proc.stderr.strip()}")
    return proc.returncode == 0


class GitMergeTreeUnsupported(ValidationError):
    code = "git_merge_tree_unsupported"


class GitRefMissing(ValidationError):
    code = "git_ref_missing"


class MergeConflict(ConflictError):
    code = "merge_conflict"

    def __init__(self, message, paths=()):
        super().__init__(message)
        self.paths = tuple(paths)


def _require_ref(repo: Path, ref: str, object_type: str) -> None:
    if _git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{{object_type}}}").returncode:
        raise GitRefMissing(f"missing {object_type} for {ref}; fetch or stage the candidate and target branch")


def _merge_tree(repo: Path, base: str, head: str, *, merge_base: str | None = None) -> str:
    options = [f"--merge-base={merge_base}"] if merge_base is not None else []
    proc = _git(repo, "merge-tree", "--write-tree", "-z", *options, base, head)
    if proc.returncode == 0:
        return check_git_sha(proc.stdout.partition("\0")[0].strip(), "merge tree")
    diagnostic = proc.stderr.strip()
    if proc.returncode == 129 or "unknown option" in diagnostic or "usage: git merge-tree" in diagnostic:
        raise GitMergeTreeUnsupported(f"Git must support merge-tree --write-tree {' '.join(options)}: {diagnostic}")
    for ref in (base, head):
        _require_ref(repo, ref, "tree")
    if merge_base is not None:
        _require_ref(repo, merge_base, "tree")
    if proc.returncode == 1:
        # Stage records end at the first empty NUL field, before human messages.
        records = proc.stdout.partition("\0\0")[0].split("\0")[1:]
        paths = sorted({line.partition("\t")[2] for line in records if "\t" in line})
        raise MergeConflict(f"merge conflict between {base[:10]} and {head[:10]}: "
                            f"resolve {', '.join(paths[:16]) or 'the conflicting changes'} and submit a new commit", paths)
    raise ValidationError(f"git merge-tree failed: {diagnostic}")


def merged_tree(repo: Path, base: str, head: str) -> str:
    return _merge_tree(repo, base, head)


def projected_pr_tree(repo: Path, base: str, head: str, strategy: str) -> str:
    if strategy != "rebase":
        return merged_tree(repo, base, head)
    # GitHub replays each non-merge commit on top of the current base.
    commits = _git(repo, "rev-list", "--reverse", "--topo-order", "--no-merges", f"{base}..{head}")
    if commits.returncode:
        for ref in (base, head):
            _require_ref(repo, ref, "commit")
        raise ValidationError(f"cannot enumerate rebase commits: {commits.stderr.strip()}")
    result = base
    for commit in commits.stdout.splitlines():
        try:
            result = _merge_tree(repo, result, commit, merge_base=f"{commit}^")
        except MergeConflict as exc:
            raise MergeConflict(f"cannot rebase {commit[:10]} onto {base[:10]}: {exc}", exc.paths) from exc
    return result


def task_delivery_path_changes(repo: Path, base: str, result: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Compare exact trees, returning (all_paths_with_copy_rename_sources, newly_added_paths)."""
    trees = _git(repo, "rev-parse", f"{base}^{{tree}}", f"{result}^{{tree}}")
    if trees.returncode or len(trees.stdout.splitlines()) != 2:
        raise ValidationError("unable to resolve task delivery trees")
    base_tree, result_tree = trees.stdout.splitlines()
    if base_tree == result_tree:
        raise ConflictError("task-linked land has no tree changes against the live target")
    proc = subprocess.run(
        ["git", "-C", str(repo), "diff", "--name-status", "-z", "--find-copies-harder",
         "--find-copies", "-l0", "--ignore-submodules=none", base_tree, result_tree, "--"],
        capture_output=True, timeout=120,
    )
    if proc.returncode:
        raise ValidationError(f"git diff failed: {os.fsdecode(proc.stderr)[:400]}")
    fields = iter(proc.stdout.rstrip(b"\0").split(b"\0"))
    paths: set[str] = set()
    added: set[str] = set()
    cr_dests: list[str] = []
    for status in fields:
        if not status:
            continue
        first = os.fsdecode(next(fields))
        paths.add(first)
        if status == b"A":
            added.add(first)
        elif status.startswith((b"C", b"R")):
            second = os.fsdecode(next(fields))
            paths.add(second)
            cr_dests.append(second)
    if cr_dests:
        ls_proc = subprocess.run(
            ["git", "-C", str(repo), "--literal-pathspecs", "ls-tree", "-r", "--name-only", "-z",
             base_tree, "--", *cr_dests],
            capture_output=True, timeout=30,
        )
        if ls_proc.returncode:
            raise ValidationError(f"git ls-tree failed: {os.fsdecode(ls_proc.stderr)[:400]}")
        existed_in_base = {os.fsdecode(p) for p in ls_proc.stdout.split(b"\0") if p}
        for dst in cr_dests:
            if dst not in existed_in_base:
                added.add(dst)
    return tuple(sorted(paths)), tuple(sorted(added))


def task_delivery_paths(repo: Path, base: str, result: str) -> tuple[str, ...]:
    """Compare exact trees, including both names of detected copies and renames."""
    return task_delivery_path_changes(repo, base, result)[0]


def task_delivery_added_paths(repo: Path, base: str, result: str) -> tuple[str, ...]:
    """Return paths newly added in result compared to base (absent from base tree)."""
    proc = subprocess.run(
        ["git", "-C", str(repo), "diff", "--name-only", "-z", "--no-renames",
         "--diff-filter=A", "--ignore-submodules=none", f"{base}^{{tree}}", f"{result}^{{tree}}", "--"],
        capture_output=True, timeout=60,
    )
    if proc.returncode:
        raise ValidationError(f"git diff added paths failed: {os.fsdecode(proc.stderr)[:400]}")
    return tuple(sorted(os.fsdecode(p) for p in proc.stdout.split(b"\0") if p))


def candidate_delivery_path_changes(repo: Path, base: str, head: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Resolve candidate merge-base diff returning (all_paths, newly_added_paths)."""
    merge_base = subprocess.run(
        ["git", "-C", str(repo), "merge-base", base, head], capture_output=True, text=True, timeout=15,
    )
    if merge_base.returncode not in (0, 1):
        raise ValidationError(f"cannot resolve candidate merge base: {merge_base.stderr.strip()}")
    return task_delivery_path_changes(repo, merge_base.stdout.strip() if merge_base.returncode == 0 else base, head)


def _hold_applied_task(
    db: StateDB, conn: Connection, project_id: str, settlement: dict[str, Any] | None,
) -> None:
    """Keep the original claim from being reaped while its applied merge awaits settlement."""
    if settlement is None:
        return
    board = TaskBoard(db)
    try:
        task = board.get(project_id, settlement["task_id"], conn=conn)
        if task.context.get("last_settled_operation_id") == settlement["operation_id"]:
            return
        board.validate_settlement_owner(task, settlement, strict=True)
    except (StaleClaimError, NotFoundError):
        # Keep the Git result even when this generation can no longer settle the task.
        _LOG.warning("ownership changed after merge for %s/%s", project_id, settlement["task_id"])
        return
    board.update_task_context(
        project_id, task.task_id,
        {"merged_pending_settlement": {**settlement, "status": "merged_pending_settlement"}}, conn=conn,
    )


def merge_local_cas(
    repo_path: Path,
    *,
    source_commit: str,
    target_branch: str = "main",
    expected_base_sha: str | None = None,
    strategy: str = "ff-only",
    commit_message: str | None = None,
    task_id: str | None = None,
    task_title: str | None = None,
    db: StateDB | None = None,
    project_id: str | None = None,
    aggregate_key: str | None = None,
    intent_id: str | None = None,
    allow_checked_out_branch: bool = False,
    allow_noop: bool = True,
    pre_ref_update_validator: Callable[[str, tuple[str, ...]], dict[str, Any] | None] | None = None,
) -> MergeResult:
    """Atomically advance `refs/heads/<target_branch>` via Git CAS (`update-ref new old`)."""
    check_git_sha(source_commit, "source_commit")
    check_branch_name(target_branch, "target_branch")
    if expected_base_sha is not None:
        check_git_sha(expected_base_sha, "expected_base_sha")

    ref = f"refs/heads/{target_branch}"
    # Guard against mutating the currently checked-out branch of a non-bare working tree
    if not allow_checked_out_branch:
        bare_proc = _git(repo_path, "rev-parse", "--is-bare-repository")
        if bare_proc.returncode == 0 and bare_proc.stdout.strip() == "false":
            head_sym = _git(repo_path, "symbolic-ref", "-q", "HEAD")
            if head_sym.returncode == 0 and head_sym.stdout.strip() == ref:
                raise ConflictError(
                    f"refusing to update checked-out branch '{target_branch}' in non-bare repo {repo_path}; "
                    "operate on a bare mirror or detach HEAD first"
                )

    cur_proc = _git(repo_path, "rev-parse", "--verify", ref)
    if cur_proc.returncode != 0:
        raise GitRefMissing(f"target branch not found: {ref}")
    old_base = cur_proc.stdout.strip()
    if expected_base_sha is not None and old_base != expected_base_sha:
        raise ConflictError(f"base branch moved: expected {expected_base_sha}, actual {old_base}")

    iid = intent_id or f"mi-{uuid.uuid4().hex[:16]}"
    ts = time.time()

    if old_base == source_commit:
        if not allow_noop:
            raise ConflictError("task-linked land head is already at the target commit")
        try:
            delete_merged_staging_refs(
                repo_path,
                commits=(source_commit,),
            )
        except Exception:
            _LOG.warning("post-merge staging ref cleanup ignored for %s", repo_path, exc_info=True)
        return MergeResult(
            merged=True,
            intent_id=iid,
            target_branch=target_branch,
            old_base_sha=old_base,
            new_head_sha=old_base,
            strategy=strategy,
            reason="already_at_commit",
        )

    if strategy == "ff-only":
        if not is_commit_ancestor(repo_path, old_base, source_commit):
            raise ConflictError(
                f"cannot fast-forward {target_branch} ({old_base[:10]}) to {source_commit[:10]}"
            )
        new_commit = source_commit
    elif strategy in ("squash", "merge"):
        tree_sha = merged_tree(repo_path, old_base, source_commit)
        msg = compose_merge_commit_message(
            repo_path,
            old_base=old_base,
            source_commit=source_commit,
            target_branch=target_branch,
            intent_id=iid,
            commit_message=commit_message,
            task_id=task_id,
            task_title=task_title,
        )
        parents = ["-p", old_base] if strategy == "squash" else ["-p", old_base, "-p", source_commit]
        ct = _git_stdin(
            repo_path,
            "-c",
            "user.name=DCP Control Plane",
            "-c",
            "user.email=dcp@localhost",
            "commit-tree",
            tree_sha,
            *parents,
            stdin_text=msg,
        )
        if ct.returncode != 0:
            raise ValidationError(f"commit-tree failed: {ct.stderr.strip()}")
        new_commit = ct.stdout.strip()
    else:
        raise ValidationError(f"unsupported merge strategy: {strategy}")

    if not allow_noop:
        paths = task_delivery_paths(repo_path, old_base, new_commit)
    elif pre_ref_update_validator is not None:
        # An unbound operation still has to respect peer reservations on
        # unchanged copy sources. Keep the original no-op semantics.
        paths = git_diff_paths(repo_path, f"{old_base}..{new_commit}")
        if paths:
            paths = task_delivery_paths(repo_path, old_base, new_commit)
    settlement = pre_ref_update_validator(new_commit, paths) if pre_ref_update_validator is not None else None

    # Publish only a validated CAS pair. A reused intent ID must never overwrite
    # another operation's crash evidence.
    if db is not None and project_id is not None and aggregate_key is not None:
        settlement_sha = db.cas.put_json(settlement).sha256 if settlement is not None else None
        with db.write() as conn:
            conn.execute(
                "INSERT INTO merge_intents(project_id, intent_id, aggregate_key, target_branch, "
                "expected_base_sha, source_commit, strategy, state, expected_result_sha, settlement_cas_sha256, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)",
                (project_id, iid, aggregate_key, target_branch, old_base, source_commit,
                 strategy, new_commit, settlement_sha, ts, max(time.time(), ts + 1e-6)),
            )

    try:
        upd = _git(repo_path, "update-ref", ref, new_commit, old_base)
        if upd.returncode != 0:
            raise ConflictError(f"atomic update-ref CAS failed: {upd.stderr.strip()}")
    except ConflictError as exc:
        if db is not None and project_id is not None:
            with db.write() as conn:
                conn.execute(
                    "UPDATE merge_intents SET state = 'failed', error = ?, updated_at = ? "
                    "WHERE project_id = ? AND intent_id = ? AND state = 'pending'",
                    (str(exc)[:500], time.time(), project_id, iid),
                )
        raise

    if db is not None and project_id is not None:
        with db.write() as conn:
            conn.execute(
                "UPDATE merge_intents SET state = 'merged', resulting_head_sha = ?, updated_at = ? "
                "WHERE project_id = ? AND intent_id = ?",
                (new_commit, time.time(), project_id, iid),
            )
            _hold_applied_task(db, conn, project_id, settlement)

    try:
        cleaned_refs = delete_merged_staging_refs(
            repo_path,
            commits=(source_commit, new_commit),
        )
        if cleaned_refs:
            _LOG.info("auto-pruned %d merged staging ref(s) in %s: %s", len(cleaned_refs), repo_path, cleaned_refs)
    except Exception:
        _LOG.warning("post-merge staging ref cleanup ignored for %s", repo_path, exc_info=True)

    return MergeResult(
        merged=True,
        intent_id=iid,
        target_branch=target_branch,
        old_base_sha=old_base,
        new_head_sha=new_commit,
        strategy=strategy,
        reason="cas_updated",
    )


def _resolve_repo_target_head(repos: list[Path], target_branch: str) -> tuple[Path | None, str | None]:
    """Return `(repo_path, head_sha)` for the first configured Git repo containing `refs/heads/<target_branch>`."""
    ref = f"refs/heads/{target_branch}"
    for repo in repos:
        if not repo.is_dir():
            continue
        try:
            proc = _git(repo, "rev-parse", "--verify", ref, timeout=15.0)
            if proc.returncode == 0 and proc.stdout.strip():
                return repo, proc.stdout.strip()
        except Exception:
            continue
    return None, None


def prepared_merge_is_applied(repo: Path, intent: Any, live_head: str) -> bool:
    base = intent["expected_base_sha"]
    candidate = intent["expected_result_sha"]
    if live_head == base or not candidate or candidate == base:
        return False
    if intent["strategy"] not in ("ff-only", "squash", "merge"):
        return False
    if intent["strategy"] == "ff-only":
        # Older writers seeded expected_result_sha before checking direction.
        # Only the later preparation write updated the initial row timestamp.
        if candidate != intent["source_commit"] or intent["updated_at"] <= intent["created_at"]:
            return False
    try:
        check_git_sha(base, "expected_base_sha")
        check_git_sha(candidate, "expected_result_sha")
        return is_commit_ancestor(repo, base, candidate) and is_commit_ancestor(repo, candidate, live_head)
    except (ValidationError, OSError, subprocess.TimeoutExpired):
        return False


def reconcile_pending_merge_intents(
    db: StateDB,
    projects: Any,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Reconcile leftover `pending` merge_intents on startup against actual Git branch refs.

    An unchanged base proves the CAS did not advance the branch. Otherwise
    require a prepared result descended from the base and reachable from the live tip.
    """
    ts = time.time() if now is None else float(now)
    project_items = projects.list() if hasattr(projects, "list") and callable(projects.list) else projects
    repos_by_project: dict[str, list[Path]] = {}
    for proj in project_items or ():
        spec = getattr(proj, "spec", proj)
        pid = str(getattr(spec, "project_id", "") or "").strip()
        if not pid:
            continue
        seen: set[Path] = set()
        paths: list[Path] = []
        for repo_path, _branch in _extract_project_repo_targets(proj):
            if not repo_path.is_dir():
                continue
            try:
                resolved = repo_path.resolve()
            except OSError:
                resolved = repo_path
            if resolved not in seen:
                seen.add(resolved)
                paths.append(resolved)
        if paths:
            repos_by_project[pid] = paths

    with db.read() as conn:
        pending_rows = conn.execute(
            "SELECT project_id, intent_id, aggregate_key, target_branch, expected_base_sha, "
            "source_commit, strategy, expected_result_sha, settlement_cas_sha256, created_at, updated_at "
            "FROM merge_intents WHERE state = 'pending' ORDER BY created_at ASC, intent_id ASC"
        ).fetchall()

    merged_ids: list[str] = []
    aborted_ids: list[str] = []
    uncertain_ids: list[str] = []

    for row in pending_rows:
        pid = str(row["project_id"])
        iid = str(row["intent_id"])
        branch = str(row["target_branch"])
        expected_base = str(row["expected_base_sha"])
        source_commit = str(row["source_commit"])
        candidate_sha = row["expected_result_sha"]

        try:
            check_branch_name(branch, "target_branch")
        except ValidationError as exc:
            with db.write() as conn:
                conn.execute(
                    "UPDATE merge_intents SET state = 'uncertain', error = ?, updated_at = ? "
                    "WHERE project_id = ? AND intent_id = ? AND state = 'pending'",
                    (f"invalid_target_branch:{exc}"[:500], ts, pid, iid),
                )
            uncertain_ids.append(iid)
            continue

        repo, live_head = _resolve_repo_target_head(repos_by_project.get(pid, []), branch)
        if repo is None or live_head is None:
            with db.write() as conn:
                conn.execute(
                    "UPDATE merge_intents SET state = 'uncertain', error = ?, updated_at = ? "
                    "WHERE project_id = ? AND intent_id = ? AND state = 'pending'",
                    ("repo_or_target_branch_unavailable_on_startup", ts, pid, iid),
                )
            uncertain_ids.append(iid)
            continue

        if live_head == expected_base:
            with db.write() as conn:
                conn.execute(
                    "UPDATE merge_intents SET state = 'failed', error = ?, updated_at = ? "
                    "WHERE project_id = ? AND intent_id = ? AND state = 'pending'",
                    ("aborted_not_applied_on_restart", ts, pid, iid),
                )
            aborted_ids.append(iid)
            continue

        if prepared_merge_is_applied(repo, row, live_head):
            settlement = db.cas.get_json(row["settlement_cas_sha256"]) if row["settlement_cas_sha256"] else None
            with db.write() as conn:
                updated = conn.execute(
                    "UPDATE merge_intents SET state = 'merged', resulting_head_sha = ?, "
                    "error = NULL, updated_at = ? "
                    "WHERE project_id = ? AND intent_id = ? AND state = 'pending'",
                    (candidate_sha, ts, pid, iid),
                )
                if updated.rowcount:
                    _hold_applied_task(db, conn, pid, settlement)
            try:
                delete_merged_staging_refs(
                    repo,
                    commits=(source_commit, candidate_sha),
                )
            except Exception:
                _LOG.warning("startup staging ref cleanup ignored for %s", repo, exc_info=True)
            merged_ids.append(iid)
        else:
            err_msg = (
                f"branch_moved_without_expected_result:live={live_head[:12]},expected={candidate_sha[:12]}"
                if candidate_sha
                else f"missing_expected_result_sha_and_branch_moved:live={live_head[:12]},base={expected_base[:12]}"
            )
            with db.write() as conn:
                conn.execute(
                    "UPDATE merge_intents SET state = 'uncertain', error = ?, updated_at = ? "
                    "WHERE project_id = ? AND intent_id = ? AND state = 'pending'",
                    (err_msg[:500], ts, pid, iid),
                )
            uncertain_ids.append(iid)

    return {
        "checked": len(pending_rows),
        "merged": merged_ids,
        "aborted": aborted_ids,
        "uncertain": uncertain_ids,
    }
