"""Optional GitHub Issues bidirectional adapter for the Local-First DCP TaskBoard.

Architectural role:
- **Single Source of Truth (Local-First)**: DCP TaskBoard (SQLite hot metadata + compressed CAS)
  is the authoritative task store (`task_authority = "dcp"`). Projects operate completely offline
  and self-sufficiently without touching GitHub unless explicitly requested.
- **Adapter, not a second PM**: This module is an optional import, mirror, and archival writeback
  adapter invoked via explicit flags (`--sync-github`, `dcp task sync-github`) or automatic
  completion writeback for tasks already bound to a GitHub Issue. It never acts as a competing
  scheduler or centralized polling PM.
- **Semantic local tasks & legacy `gh-<N>` compatibility**: Semantic local tasks (`<PREFIX>-<N>`)
  linked via `context.issue_number` always take precedence over legacy `gh-<N>` records when both
  reference the same Issue; purely external GitHub imports continue to map cleanly to `gh-<N>`.

Resilience guarantees:
- Pulling issues caches full `issue.body` in compressed CAS (pinned per `(project, task, slot)`)
  while keeping SQLite hot metadata compact.
- Uses per-call completeness & per-page ETag 304 tracking (never misclassifying PR-mixed or
  multi-page partial responses as full snapshots).
- Preserves versioned `local_edit_drift` fields on pull and clears only confirmed revisions on
  writeback.
- Executes completion writebacks atomically via generation-fenced `github_pending_close` intents
  with write-ahead `uncertain` durability and step-level receipt verification (zero duplicate
  comments, permanent-error isolation, transient backoff).
"""

from __future__ import annotations

import re
import uuid
import threading
import time
from datetime import datetime
from typing import Any

from ..core.errors import UnavailableError, ValidationError
from ..core.projects import ProjectRegistry, ProjectSpec
from ..core.schema import sha256_bytes, sha256_json
from ..core.tasks.models import github_create_snapshot
from ..core.tasks import GITHUB_SYNCED_TASK_FIELDS, TaskBoard, TaskRecord, TaskSpec
from ..plugins import default_registry
from ..plugins.protocol import PluginRegistry
from ..providers.github import (
    _CHECKBOX_RE,
    _DEPENDS_LINE_RE,
    _PATHS_LINE_RE,
    _PRIORITY_LINE_RE,
    GitHubProvider,
    parse_issue_task_metadata,
)
from .github_policy import resolve_github_sync_policy
from .goal_catalog import (
    CatalogChanged,
    catalog_snapshots,
    completion_requirements,
    reconcile_goal_alignment,
)

# ---------------------------------------------------------------------------
# 1. Constants, identity/source helpers & per-task writeback locks
# ---------------------------------------------------------------------------

_GITHUB_SYNCED_TASK_FIELDS = GITHUB_SYNCED_TASK_FIELDS
_GITHUB_LINKED_SOURCES = frozenset({"github_issue", "dcp_local_synced"})
_UNCERTAIN_ERROR_KINDS = frozenset({"network_timeout", "timeout", "uncertain_verify"})
_CLAIM_SKIP_REASONS = frozenset({"not_done", "stale_generation", "in_flight", "no_linked_issue", "not_found"})

_ACCEPTANCE_HEADING_RE = re.compile(
    r"(?im)^#{1,6}\s*(?:(?:fix\s+)?acceptance(?:\s+criteria)?|(?:fix\s+)?ac|验收标准|验收条件|验收清单)\b.*$"
)
_ANY_HEADING_RE = re.compile(r"^#{1,6}\s+\S")

_WRITEBACK_LOCKS_GUARD = threading.Lock()
_WRITEBACK_LOCKS: dict[tuple[str, str], threading.Lock] = {}


def _writeback_lock_for(project_id: str, task_id: str) -> threading.Lock:
    """Return a per-(project, task) mutex serializing concurrent outbound GitHub writes."""
    key = (project_id, task_id)
    with _WRITEBACK_LOCKS_GUARD:
        lock = _WRITEBACK_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _WRITEBACK_LOCKS[key] = lock
        return lock


def _is_positive_issue_number(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _parse_legacy_gh_task_id(task_id: str) -> int | None:
    if task_id.startswith("gh-") and task_id[3:].isdigit():
        val = int(task_id[3:])
        return val if val > 0 else None
    return None


def _is_github_linked_source(source: Any) -> bool:
    return source in _GITHUB_LINKED_SOURCES


def _normalize_task_labels(raw_labels: Any) -> list[str]:
    return [str(lbl).strip() for lbl in (raw_labels or ()) if isinstance(lbl, str) and str(lbl).strip()]


def _extract_unavailable_error_meta(exc: UnavailableError) -> tuple[str, bool]:
    err_kind = str(getattr(exc, "error_kind", "transient") or "transient")
    retryable = bool(getattr(exc, "retryable", True))
    return err_kind, retryable


def _backoff_seconds(attempts: int) -> float:
    return float(min(3600.0, 30.0 * (2 ** min(max(0, attempts - 1), 7))))


def linked_issue_number(task: TaskRecord) -> int | None:
    """Return positive GitHub issue number if the task is bound to a GitHub Issue."""
    issue_num = task.context.get("issue_number")
    if _is_positive_issue_number(issue_num):
        return issue_num
    return _parse_legacy_gh_task_id(task.task_id)


def _refresh_github_issue_counts(
    projects: ProjectRegistry,
    tasks: TaskBoard,
    github: GitHubProvider,
    project_id: str,
    *,
    force: bool = False,
) -> dict[str, Any] | None:
    """Persist lightweight GraphQL open/closed totals in KV (1 API call only when changed or cold)."""
    existing = tasks.db.kv_get(project_id, "github_progress", "summary")
    if not force and existing is not None and isinstance(existing[1], dict):
        return existing[1]
    proj = projects.get(project_id)
    gh_cfg = proj.spec.config.get("github_sync") or {}
    raw_scopes = gh_cfg.get("progress_scopes") if isinstance(gh_cfg, dict) else None
    scopes = tuple(raw_scopes) if isinstance(raw_scopes, list) else ()
    try:
        counts = github.fetch_issue_counts(proj.spec, scopes=scopes)
    except Exception:
        return existing[1] if (existing is not None and isinstance(existing[1], dict)) else None
    tasks.db.kv_cas_put(project_id, "github_progress", "summary", counts)
    return counts


def compute_overall_progress(
    tasks_list: list[Any],
    github_counts: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Merge historical GitHub closed/open totals with active TaskBoard tasks without double counting."""
    if not isinstance(github_counts, dict):
        return None
    gh_closed = int(github_counts.get("closed", 0))
    gh_open = int(github_counts.get("open", 0))
    if gh_closed + gh_open <= 0:
        return None

    local_only_total = 0
    local_only_done = 0
    local_done_open_on_gh = 0
    for t in tasks_list:
        st = t.state if hasattr(t, "state") else t.get("state")
        if st == "cancelled":
            continue
        ctx = t.context if hasattr(t, "context") else (t.get("context") or {})
        if not (_is_github_linked_source(ctx.get("source")) or _is_positive_issue_number(ctx.get("issue_number"))):
            local_only_total += 1
            local_only_done += int(st == "done")
        elif st == "done" and str(ctx.get("github_state") or "open").lower() == "open":
            local_done_open_on_gh += 1

    overall_done = gh_closed + local_done_open_on_gh + local_only_done
    overall_total = gh_closed + gh_open + local_only_total
    pct = round((overall_done / overall_total) * 100.0, 1) if overall_total else 0.0
    return {
        "done": overall_done,
        "total": overall_total,
        "completion_pct": pct,
        "github_closed": gh_closed,
        "github_open": gh_open,
        "local_done_pending_close": local_done_open_on_gh,
        "local_only_total": local_only_total,
        "scopes": list(github_counts.get("scopes") or ()),
        "fetched_at": github_counts.get("fetched_at"),
    }


# ---------------------------------------------------------------------------
# 3. Markdown formatting & lossless metadata patching
# ---------------------------------------------------------------------------


def _receipt_marker(project_id: str, task_id: str, generation: int) -> str:
    return f"<!-- dcp-receipt:{project_id}:{task_id}:gen-{int(generation)} -->"


def _strip_issue_prefix_from_title(title: str, issue_number: int) -> str:
    m = re.match(rf"^#{issue_number}(?:(?:\s*[:：\-—]\s*)|\s+)(.+)$", title.strip())
    if m and m.group(1).strip():
        return m.group(1).strip()
    return title.strip()


def _format_dependency_refs(depends_on: tuple[str, ...] | list[str]) -> list[str]:
    """Format TaskBoard dependency IDs losslessly for `parse_issue_task_metadata`."""
    formatted: list[str] = []
    for dep in depends_on:
        gh_num = _parse_legacy_gh_task_id(dep)
        formatted.append(f"#{gh_num}" if gh_num is not None else f"`{dep}`")
    return formatted


def _replace_or_append_meta_line(body: str, pattern: re.Pattern[str], replacement_line: str) -> str:
    lines = body.splitlines()
    out: list[str] = []
    replaced = False
    for line in lines:
        if pattern.match(line):
            if not replaced:
                out.append(replacement_line)
                replaced = True
            # Drop duplicate stale metadata lines so re-parsing sees only the canonical updated line.
            continue
        out.append(line)
    if not replaced:
        if out and out[-1].strip():
            out.append("")
        out.append(replacement_line)
    return "\n".join(out)


def _format_acceptance_checkbox(item: str) -> str:
    s = item.strip()
    m = re.match(r"^(?:[-*]\s*)?\[([ xX])\]\s*(.*)$", s)
    if m:
        mark = "x" if m.group(1).lower() == "x" else " "
        return f"- [{mark}] {m.group(2).strip()}"
    return f"- [ ] {s}"


def _replace_or_append_acceptance_block(body: str, acceptance: tuple[str, ...]) -> str:
    new_lines = [_format_acceptance_checkbox(it) for it in acceptance if it.strip()]
    lines = body.splitlines()

    # Prefer scoped replacement inside an explicit Acceptance heading section so unrelated checklists stay untouched.
    sec_start: int | None = None
    sec_end: int = len(lines)
    for idx, line in enumerate(lines):
        if _ACCEPTANCE_HEADING_RE.match(line.strip()):
            sec_start = idx + 1
            for j in range(sec_start, len(lines)):
                if _ANY_HEADING_RE.match(lines[j].strip()):
                    sec_end = j
                    break
            break

    if sec_start is not None:
        out = list(lines[:sec_start])
        inserted = False
        for line in lines[sec_start:sec_end]:
            if _CHECKBOX_RE.match(line):
                if not inserted:
                    out.extend(new_lines)
                    inserted = True
                continue
            out.append(line)
        if not inserted and new_lines:
            out.extend(new_lines)
        out.extend(lines[sec_end:])
        return "\n".join(out)

    # When no explicit Acceptance heading exists, append a dedicated section instead of deleting unrelated checklists.
    out = list(lines)
    if new_lines:
        if out and out[-1].strip():
            out.append("")
        out.append("## Acceptance Criteria")
        out.extend(new_lines)
    return "\n".join(out)


def _extract_acceptance_block_from_body(body: str) -> str:
    """Return the raw Acceptance heading + section from `body` (including heading line), or empty string."""
    lines = (body or "").splitlines()
    for idx, line in enumerate(lines):
        if _ACCEPTANCE_HEADING_RE.match(line.strip()):
            end = len(lines)
            for j in range(idx + 1, len(lines)):
                if _ANY_HEADING_RE.match(lines[j].strip()):
                    end = j
                    break
            return "\n".join(lines[idx:end]).strip()
    return ""


def _patch_issue_body_from_task(
    body: str,
    task: TaskRecord,
    fields: set[str],
    *,
    project_id: str | None = None,
    description_text: str | None = None,
) -> str:
    updated = body or ""
    if "description" in fields and description_text is not None:
        # Rebuild issue body from updated description while preserving structured metadata, AC section,
        # and any existing `<!-- dcp-task:... -->` mirror marker without duplicating sections.
        orig_body = updated
        orig_marker_match = _DCP_TASK_MARKER_RE.search(orig_body)
        orig_marker = orig_marker_match.group(0) if orig_marker_match else (
            _dcp_task_marker(project_id, task.task_id)
            if (project_id and task.context.get("source") == "dcp_local_synced")
            else ""
        )
        orig_ac_block = _extract_acceptance_block_from_body(orig_body)
        orig_has_prio = _PRIORITY_LINE_RE.search(orig_body) is not None
        orig_has_deps = _DEPENDS_LINE_RE.search(orig_body) is not None
        orig_has_paths = _PATHS_LINE_RE.search(orig_body) is not None

        sections: list[str] = []
        clean_desc = description_text.strip()
        if clean_desc:
            sections.append(clean_desc)

        desc_has_prio = _PRIORITY_LINE_RE.search(clean_desc) is not None
        desc_has_deps = _DEPENDS_LINE_RE.search(clean_desc) is not None
        desc_has_paths = _PATHS_LINE_RE.search(clean_desc) is not None
        desc_has_ac = _ACCEPTANCE_HEADING_RE.search(clean_desc) is not None

        meta_lines: list[str] = []
        if ("priority" in fields or orig_has_prio) and not desc_has_prio:
            meta_lines.append(f"Priority: {task.priority}")
        if ("depends_on" in fields or orig_has_deps or task.depends_on) and not desc_has_deps:
            formatted_deps = _format_dependency_refs(task.depends_on)
            meta_lines.append(f"Depends on: {', '.join(formatted_deps) if formatted_deps else 'none'}")
        if ("owned_paths" in fields or orig_has_paths or task.owned_paths) and not desc_has_paths:
            meta_lines.append(f"Owned paths: {', '.join(task.owned_paths) if task.owned_paths else 'none'}")
        if meta_lines:
            sections.append("\n".join(meta_lines))

        if not desc_has_ac:
            if "acceptance" in fields:
                if task.acceptance:
                    ac_lines = ["## Acceptance criteria"] + [
                        _format_acceptance_checkbox(it) for it in task.acceptance if it.strip()
                    ]
                    if len(ac_lines) > 1:
                        sections.append("\n".join(ac_lines))
            elif orig_ac_block:
                sections.append(orig_ac_block)
            elif task.acceptance:
                ac_lines = ["## Acceptance criteria"] + [
                    _format_acceptance_checkbox(it) for it in task.acceptance if it.strip()
                ]
                if len(ac_lines) > 1:
                    sections.append("\n".join(ac_lines))

        updated = "\n\n".join(s for s in sections if s)
        if orig_marker and not _DCP_TASK_MARKER_RE.search(updated):
            updated = f"{updated}\n\n{orig_marker}" if updated else orig_marker

    if "priority" in fields:
        updated = _replace_or_append_meta_line(updated, _PRIORITY_LINE_RE, f"Priority: {task.priority}")
    if "depends_on" in fields:
        formatted_deps = _format_dependency_refs(task.depends_on)
        dep_val = ", ".join(formatted_deps) if formatted_deps else "none"
        updated = _replace_or_append_meta_line(updated, _DEPENDS_LINE_RE, f"Depends on: {dep_val}")
    if "owned_paths" in fields:
        path_val = ", ".join(task.owned_paths) if task.owned_paths else "none"
        updated = _replace_or_append_meta_line(updated, _PATHS_LINE_RE, f"Owned paths: {path_val}")
    if "acceptance" in fields:
        updated = _replace_or_append_acceptance_block(updated, task.acceptance)
    return updated


def _dcp_task_marker(project_id: str, task_id: str) -> str:
    return f"<!-- dcp-task:{project_id}:{task_id} -->"


def _body_has_dcp_task_marker(body: str, project_id: str, task_id: str) -> bool:
    """Return True if `body` contains the exact `dcp-task` marker for `(project_id, task_id)` or `<task_id>`."""
    if not body:
        return False
    pid_esc = re.escape(project_id)
    tid_esc = re.escape(task_id)
    pattern = rf"<!--\s*dcp-task\s*:\s*(?:{pid_esc}\s*:\s*)?{tid_esc}\s*-->"
    return re.search(pattern, body) is not None


_DCP_TASK_MARKER_RE = re.compile(r"<!--\s*dcp-task\s*:\s*([^\s:>]+?)(?:\s*:\s*([^\s:>]+?))?\s*-->")


def _extract_dcp_task_marker_task_id(body: str, project_id: str) -> str | None:
    """Extract the `task_id` from a `dcp-task` marker in `body` if it belongs to `project_id`."""
    if not body:
        return None
    for match in _DCP_TASK_MARKER_RE.finditer(body):
        first, second = match.group(1), match.group(2)
        if second is not None:
            if first == project_id:
                return second
        elif first:
            return first
    return None


def _find_existing_remote_issue_by_marker(
    spec: ProjectSpec,
    github: GitHubProvider,
    project_id: str,
    task_id: str,
    *,
    max_pages: int = 3,
    earliest_attempt: float | None = None,
) -> Any | None:
    """Best-effort idempotent lookup for an already-created mirror issue carrying the `dcp-task` marker."""
    issues: list[Any] = []
    complete = False
    try:
        if callable(getattr(github, "list_issues_snapshot", None)):
            snap = github.list_issues_snapshot(spec, state="all", max_pages=max_pages)
            complete = bool(getattr(snap, "complete", False))
            issues = list(getattr(snap, "issues", ()) or ())
        elif callable(getattr(github, "list_issues", None)):
            issues = list(github.list_issues(spec, state="all", max_pages=max_pages) or ())
            # This compatibility API omits PRs and pagination metadata.
    except Exception as exc:
        if earliest_attempt is not None and isinstance(exc, UnavailableError):
            raise
        if earliest_attempt is not None:
            raise UnavailableError(f"issue lookup failed: {exc}") from exc
        return None

    matches = [
        iss
        for iss in issues
        if _is_positive_issue_number(getattr(iss, "number", None))
        and _body_has_dcp_task_marker(str(getattr(iss, "body", "") or ""), project_id, task_id)
    ]
    if not matches:
        if earliest_attempt is not None and not complete:
            # The snapshot is ordered by updated_at descending. Issues older than the
            # first create attempt cannot contain a mirror created by that attempt.
            oldest = getattr(issues[-1], "updated_at", None) if issues else None
            try:
                oldest_time = datetime.fromisoformat(oldest.replace("Z", "+00:00")) if oldest else None
                covers_attempt = oldest_time is not None and oldest_time.timestamp() < int(earliest_attempt)
            except (ValueError, OverflowError):
                covers_attempt = False
            if not covers_attempt:
                raise UnavailableError("incomplete issue lookup; deferred pending creation")
        return None
    matches.sort(
        key=lambda iss: (0 if str(getattr(iss, "state", "open") or "open").lower() == "open" else 1, int(iss.number))
    )
    return matches[0]


def _format_issue_body_from_task(
    project_id: str,
    task: TaskRecord,
    *,
    description: str = "",
) -> str:
    """Format a local task into clean Markdown lossless for `parse_issue_task_metadata`."""
    sections: list[str] = []
    clean_desc = (description or "").strip()
    if clean_desc:
        sections.append(clean_desc)

    meta_lines: list[str] = [f"Priority: {int(task.priority)}"]
    if task.depends_on:
        meta_lines.append(f"Depends on: {', '.join(_format_dependency_refs(task.depends_on))}")
    if task.owned_paths:
        meta_lines.append(f"Owned paths: {', '.join(task.owned_paths)}")
    sections.append("\n".join(meta_lines))

    if task.acceptance:
        ac_lines = ["## Acceptance criteria"]
        for item in task.acceptance:
            if item and item.strip():
                ac_lines.append(_format_acceptance_checkbox(item))
        if len(ac_lines) > 1:
            sections.append("\n".join(ac_lines))

    sections.append(_dcp_task_marker(project_id, task.task_id))
    return "\n\n".join(sections)


def _format_completion_comment(
    task_id: str,
    owner_thread: str | None,
    summary: dict[str, Any] | None,
    *,
    receipt_marker: str | None = None,
) -> str:
    lines = [
        f"Completed via DCP TaskBoard (`{task_id}`).",
        "",
    ]
    if owner_thread:
        lines.append(f"- **Worker**: `{owner_thread}`")
    if isinstance(summary, dict):
        if summary.get("commit_sha"):
            lines.append(f"- **Commit**: `{summary['commit_sha']}`")
        if summary.get("pr_number"):
            lines.append(f"- **PR**: #{summary['pr_number']}")
        if summary.get("verification_run_id"):
            lines.append(f"- **Verification**: `{summary['verification_run_id']}`")
        if summary.get("note"):
            lines.append(f"- **Summary**: {str(summary['note'])[:400]}")
    if receipt_marker:
        lines.append("")
        lines.append(receipt_marker)
    return "\n".join(lines)


def _format_task_update_comment(
    task_id: str,
    changed_fields: list[str],
    *,
    actor: str,
    reason: str | None,
    update_marker: str | None = None,
) -> str:
    lines = [
        f"Updated via DCP TaskBoard (`{task_id}`) by `{actor}`.",
        "",
    ]
    if reason:
        lines.append(f"- **Reason**: {reason[:400]}")
    if changed_fields:
        lines.append(f"- **Changed fields**: {', '.join(f'`{f}`' for f in changed_fields)}")
    if update_marker:
        lines.append("")
        lines.append(update_marker)
    return "\n".join(lines)


def _format_catalog_governance_comment(
    *,
    commit_sha: str,
    actor: str,
    reason: str,
    diff_summary: dict[str, Any],
    bullets: list[str],
) -> str:
    lines = [
        f"Acceptance catalog governance update landed (`{commit_sha[:12]}`) by `{actor}`.",
        "",
        f"- **Reason**: {reason[:400]}",
        f"- **Score guard**: `earned` unchanged/non-increasing "
        f"({diff_summary.get('earned_before', 0)} -> {diff_summary.get('earned_after', 0)})",
    ]
    if bullets:
        lines.append("- **Impact on this issue**:")
        for b in bullets[:10]:
            lines.append(f"  - {b}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 4. Generation-fenced completion writeback & pending-closure replay
# ---------------------------------------------------------------------------


def _pending_close_needs_verify(pending: dict[str, Any]) -> bool:
    """Return True when a pending close intent may have an unverified remote side-effect."""
    return (
        str(pending.get("state") or "") == "uncertain"
        or (bool(pending.get("comment_attempted")) and not bool(pending.get("comment_posted")))
        or (bool(pending.get("close_attempted")) and not bool(pending.get("issue_closed")))
    )


def _stale_generation_result(task_id: str, issue_num: int) -> dict[str, Any]:
    return {"synced": False, "reason": "stale_generation", "task_id": task_id, "issue_number": issue_num}


def _verify_uncertain_completion_state(
    proj: Any,
    tasks: TaskBoard,
    github: GitHubProvider,
    project_id: str,
    task_id: str,
    *,
    cur_gen: int,
    issue_num: int,
    in_flight_token: str,
    effective_close: bool,
    claim_obj: dict[str, Any],
    comment_posted: bool,
    issue_closed: bool,
    marker: str,
    ts: float,
) -> tuple[bool, bool, bool]:
    """Verify remote issue & receipt comments before replaying an uncertain completion writeback.

    Returns `(comment_posted, issue_closed, still_valid_generation)`.
    """
    if effective_close and not issue_closed:
        remote_issue = github.get_issue(proj.spec, issue_num)
        if remote_issue.state == "closed":
            issue_closed = True
    if not comment_posted:
        if hasattr(github, "list_issue_comments_all"):
            existing_comments, comments_complete = github.list_issue_comments_all(proj.spec, issue_num)
        else:
            existing_comments = github.list_issue_comments(proj.spec, issue_num, per_page=100)
            comments_complete = len(existing_comments) < 100
        if any(marker in str(c.get("body") or "") for c in existing_comments):
            comment_posted = True
            next_state = (
                "uncertain"
                if (effective_close and not issue_closed and claim_obj.get("close_attempted"))
                else "pending"
            )
            ok = tasks.advance_github_pending_close(
                project_id,
                task_id,
                expected_generation=cur_gen,
                in_flight_token=in_flight_token,
                pending_update={
                    "comment_posted": True,
                    "issue_closed": issue_closed,
                    "state": next_state,
                },
                extra_ctx={"github_synced_comment_gen": cur_gen},
                now=ts,
            )
            if not ok:
                return comment_posted, issue_closed, False
        elif not comments_complete:
            raise UnavailableError(
                f"incomplete comment pagination while verifying uncertain receipt for issue #{issue_num}",
                error_kind="uncertain_verify",
                retryable=True,
            )
    return comment_posted, issue_closed, True


def _execute_claimed_completion_sync(
    projects: ProjectRegistry,
    tasks: TaskBoard,
    github: GitHubProvider,
    project_id: str,
    task_id: str,
    task: TaskRecord,
    claim_obj: dict[str, Any],
    *,
    ts: float,
) -> dict[str, Any]:
    """Execute one atomically claimed, generation-fenced completion sync with write-ahead `uncertain` durability."""
    cur_gen = int(claim_obj["generation"])
    issue_num = int(claim_obj["issue_number"])
    in_flight_token = str(claim_obj["in_flight_token"])
    proj = projects.get(project_id)
    policy = resolve_github_sync_policy(proj.spec)
    explicit = claim_obj.get("sync_explicit", task.context.get("sync_github_on_complete")) is True
    if not policy["enabled"] or not (explicit or policy["auto_close_on_complete"]):
        tasks.advance_github_pending_close(
            project_id, task_id, expected_generation=cur_gen, in_flight_token=in_flight_token,
            pending_update={"in_flight_token": None, "in_flight_until": None}, now=ts,
        )
        reason = "auto_close_disabled" if policy["enabled"] else "github_sync_disabled"
        return {"synced": False, "reason": reason, "task_id": task_id}
    effective_close = bool(claim_obj.get("close_issue", True))
    comment_posted = bool(claim_obj.get("comment_posted", False))
    issue_closed = bool(claim_obj.get("issue_closed", False))
    marker = _receipt_marker(project_id, task_id, cur_gen)

    # Uncertain outcome settlement: verify remote state & paginated comments BEFORE ever replaying a write.
    if _pending_close_needs_verify(claim_obj):
        comment_posted, issue_closed, still_valid = _verify_uncertain_completion_state(
            proj,
            tasks,
            github,
            project_id,
            task_id,
            cur_gen=cur_gen,
            issue_num=issue_num,
            in_flight_token=in_flight_token,
            effective_close=effective_close,
            claim_obj=claim_obj,
            comment_posted=comment_posted,
            issue_closed=issue_closed,
            marker=marker,
            ts=ts,
        )
        if not still_valid:
            return _stale_generation_result(task_id, issue_num)

    summary = task.context.get("completion_summary")
    comment_res: dict[str, Any] | None = None
    if not comment_posted:
        # Write-ahead durability: mark `uncertain` + `comment_attempted` BEFORE sending the POST request
        # so a process crash after GitHub accepts the POST forces comment verification on restart.
        if not tasks.advance_github_pending_close(
            project_id,
            task_id,
            expected_generation=cur_gen,
            in_flight_token=in_flight_token,
            pending_update={"state": "uncertain", "comment_attempted": True},
            now=ts,
        ):
            return _stale_generation_result(task_id, issue_num)
        comment_body = _format_completion_comment(
            task.task_id,
            task.owner_thread,
            summary,
            receipt_marker=marker,
        )
        comment_res = github.comment_issue(proj.spec, issue_num, comment_body)
        comment_posted = True
        if effective_close:
            if not tasks.advance_github_pending_close(
                project_id,
                task_id,
                expected_generation=cur_gen,
                in_flight_token=in_flight_token,
                pending_update={
                    "comment_posted": True,
                    "comment_attempted": True,
                    "state": "pending",
                    "last_error": None,
                    "error_kind": None,
                },
                extra_ctx={"github_synced_comment_gen": cur_gen},
                now=ts,
            ):
                return _stale_generation_result(task_id, issue_num)
        else:
            settled = tasks.advance_github_pending_close(
                project_id,
                task_id,
                expected_generation=cur_gen,
                in_flight_token=in_flight_token,
                clear_pending=True,
                extra_ctx={"github_synced_comment_gen": cur_gen, "github_synced_at": ts},
                now=ts,
            )
            if not settled:
                return _stale_generation_result(task_id, issue_num)
            return {
                "synced": True,
                "already_synced": False,
                "task_id": task_id,
                "issue_number": issue_num,
                "closed": False,
                "github_result": comment_res,
            }

    close_res: dict[str, Any] = {"number": issue_num, "state": "closed", "comment": comment_res}
    if effective_close and not issue_closed:
        if not tasks.advance_github_pending_close(
            project_id,
            task_id,
            expected_generation=cur_gen,
            in_flight_token=in_flight_token,
            pending_update={"state": "uncertain", "close_attempted": True},
            now=ts,
        ):
            return _stale_generation_result(task_id, issue_num)
        closed_raw = github.close_issue_only(proj.spec, issue_num)
        close_res = {**closed_raw, "comment": comment_res}
        issue_closed = True

    ctx_patch: dict[str, Any] = {
        "github_synced_comment_gen": cur_gen,
        "github_synced_at": ts,
    }
    if effective_close and issue_closed:
        ctx_patch["github_synced_done"] = True
        ctx_patch["github_synced_done_gen"] = cur_gen
        ctx_patch["github_state"] = "closed"
    settled = tasks.advance_github_pending_close(
        project_id,
        task_id,
        expected_generation=cur_gen,
        in_flight_token=in_flight_token,
        clear_pending=True,
        extra_ctx=ctx_patch,
        now=ts,
    )
    if not settled:
        return _stale_generation_result(task_id, issue_num)
    return {
        "synced": True,
        "already_synced": False,
        "task_id": task_id,
        "issue_number": issue_num,
        "closed": effective_close and issue_closed,
        "github_result": close_res,
    }


def _claim_completion_sync(
    projects: ProjectRegistry,
    tasks: TaskBoard,
    project_id: str,
    task_id: str,
    *,
    close_issue: bool,
    expected_generation: int | None,
    now: float | None,
    raise_on_not_found: bool,
    include_queued_retry: bool,
) -> tuple[Any, float, TaskRecord | None, dict[str, Any] | None, dict[str, Any] | None]:
    """Claim a pending GitHub completion intent or return an early-exit response payload."""
    proj = projects.get(project_id)
    ts = time.time() if now is None else now
    policy = resolve_github_sync_policy(proj.spec)
    if not policy["enabled"]:
        return proj, ts, None, None, {"synced": False, "reason": "github_sync_disabled"}
    task, claim_obj, status = tasks.claim_github_pending_close(
        project_id,
        task_id,
        expected_generation=expected_generation,
        close_issue=close_issue,
        require_explicit_sync=not policy["auto_close_on_complete"],
        now=ts,
    )
    if status == "not_found":
        if raise_on_not_found:
            raise ValidationError(f"task not found: {project_id}/{task_id}")
        early: dict[str, Any] = {"synced": False, "reason": "not_found", "task_id": task_id}
        if include_queued_retry:
            early["queued_retry"] = False
        return proj, ts, None, None, early
    if status == "already_synced":
        return (
            proj,
            ts,
            task,
            None,
            {
                "synced": True,
                "already_synced": True,
                "task_id": task_id,
                "issue_number": linked_issue_number(task) if task is not None else None,
            },
        )
    if status != "claimed" or task is None or claim_obj is None:
        early = {
            "synced": False,
            "reason": status,
            "task_id": task_id,
            "issue_number": linked_issue_number(task) if task is not None else None,
        }
        if include_queued_retry:
            early["queued_retry"] = False
        return proj, ts, task, None, early
    return proj, ts, task, claim_obj, None


def sync_task_completion_to_github(
    projects: ProjectRegistry,
    tasks: TaskBoard,
    github: GitHubProvider,
    project_id: str,
    task_id: str,
    *,
    close_issue: bool = True,
    expected_generation: int | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Post an idempotent, exclusively claimed, generation-fenced completion receipt comment and close GitHub issue."""
    proj, ts, task, claim_obj, early = _claim_completion_sync(
        projects,
        tasks,
        project_id,
        task_id,
        close_issue=close_issue,
        expected_generation=expected_generation,
        now=now,
        raise_on_not_found=True,
        include_queued_retry=False,
    )
    if early is not None or task is None or claim_obj is None:
        return early or {"synced": False, "reason": "not_claimed", "task_id": task_id}
    return _execute_claimed_completion_sync(
        projects, tasks, github, project_id, task_id, task, claim_obj, ts=ts
    )


def sync_task_completion_best_effort(
    projects: ProjectRegistry,
    tasks: TaskBoard,
    github: GitHubProvider,
    project_id: str,
    task_id: str,
    *,
    close_issue: bool = True,
    expected_generation: int | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Attempt GitHub completion sync; on `UnavailableError`, atomically record retry/uncertain state under the same lease."""
    proj, ts, task, claim_obj, early = _claim_completion_sync(
        projects,
        tasks,
        project_id,
        task_id,
        close_issue=close_issue,
        expected_generation=expected_generation,
        now=now,
        raise_on_not_found=False,
        include_queued_retry=True,
    )
    if early is not None or task is None or claim_obj is None:
        return early or {"synced": False, "queued_retry": False, "reason": "not_claimed", "task_id": task_id}

    cur_gen = int(claim_obj["generation"])
    in_flight_token = str(claim_obj["in_flight_token"])
    try:
        return _execute_claimed_completion_sync(
            projects, tasks, github, project_id, task_id, task, claim_obj, ts=ts
        )
    except UnavailableError as exc:
        err_kind, retryable = _extract_unavailable_error_meta(exc)
        try:
            live_task = tasks.get(project_id, task_id)
            live_pending = (
                live_task.context.get("github_pending_close")
                if isinstance(live_task.context.get("github_pending_close"), dict)
                else claim_obj
            )
            attempts = int(live_pending.get("attempts") or 0) + 1
            stay_uncertain = _pending_close_needs_verify(live_pending) or err_kind in _UNCERTAIN_ERROR_KINDS
            if not retryable:
                next_state = "permanent_error"
                next_attempt_at: float | None = None
            elif stay_uncertain:
                # Never downgrade an uncertain write back to plain `pending` (even on subsequent 503!).
                next_state = "uncertain"
                next_attempt_at = ts + _backoff_seconds(attempts)
            else:
                next_state = "pending"
                next_attempt_at = ts + _backoff_seconds(attempts)
            tasks.advance_github_pending_close(
                project_id,
                task_id,
                expected_generation=cur_gen,
                in_flight_token=in_flight_token,
                pending_update={
                    "state": next_state,
                    "attempts": attempts,
                    "next_attempt_at": next_attempt_at,
                    "in_flight_token": None,
                    "in_flight_until": None,
                    "last_error": str(exc)[:240],
                    "error_kind": err_kind,
                },
                now=ts,
            )
        except Exception:
            pass
        return {
            "synced": False,
            "queued_retry": retryable,
            "error_kind": err_kind,
            "error": str(exc),
        }


def replay_pending_github_closures(
    projects: ProjectRegistry,
    tasks: TaskBoard,
    github: GitHubProvider,
    project_id: str,
    *,
    max_items: int = 20,
    now: float | None = None,
) -> dict[str, Any]:
    """Fairly replay due `github_pending_close` intents without letting permanent per-task errors head-of-line block."""
    ts = time.time() if now is None else now
    all_tasks = tasks.list_tasks(project_id)
    due: list[tuple[float, float, str, int, dict[str, Any]]] = []
    non_due_active = 0
    permanent_count = 0

    policy = resolve_github_sync_policy(projects.get(project_id).spec)
    for t in all_tasks:
        pending = t.context.get("github_pending_close")
        if not isinstance(pending, dict) or not policy["enabled"]:
            continue
        if not (policy["auto_close_on_complete"] or pending.get("sync_explicit", t.context.get("sync_github_on_complete")) is True):
            continue
        cur_gen = int(t.context.get("completion_gen") or 0)
        p_gen = int(pending.get("generation") or 0)
        synced_this_gen = t.context.get("github_synced_done_gen") == cur_gen and cur_gen > 0
        if t.state != "done" or synced_this_gen or (p_gen and cur_gen and p_gen != cur_gen):
            # Safely let the atomic transactional claim helper clean stale intents without racing live mutations.
            tasks.claim_github_pending_close(project_id, t.task_id, expected_generation=p_gen or cur_gen, now=ts)
            continue
        if str(pending.get("state") or "pending") == "permanent_error":
            permanent_count += 1
            continue
        in_flight_until = pending.get("in_flight_until")
        if pending.get("in_flight_token") and isinstance(in_flight_until, (int, float)) and in_flight_until > ts:
            non_due_active += 1
            continue
        next_at = float(pending.get("next_attempt_at") or 0.0)
        queued_at = float(pending.get("queued_at") or t.updated_at or 0.0)
        if next_at <= ts:
            due.append((next_at, queued_at, t.task_id, p_gen or cur_gen, pending))
        else:
            non_due_active += 1

    due.sort(key=lambda item: (item[0], item[1], item[2]))
    cap = max(1, int(max_items))
    selected = due[:cap]
    overflow_due = max(0, len(due) - len(selected))

    replayed: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    closed_count = 0
    circuit_broken = False
    remaining_selected = 0

    for idx, (_, _, tid, expected_gen, pending) in enumerate(selected):
        res = sync_task_completion_best_effort(
            projects,
            tasks,
            github,
            project_id,
            tid,
            close_issue=bool(pending.get("close_issue", True)),
            expected_generation=expected_gen,
            now=ts,
        )
        if res.get("synced"):
            replayed.append(
                {
                    "task_id": tid,
                    "issue_number": res.get("issue_number"),
                    "closed": bool(res.get("closed")),
                }
            )
            if res.get("closed"):
                closed_count += 1
            continue
        if res.get("reason") in _CLAIM_SKIP_REASONS:
            continue
        err_kind = str(res.get("error_kind") or "transient")
        failed.append({"task_id": tid, "error_kind": err_kind, "error": str(res.get("error") or "")[:240]})
        if not res.get("queued_retry", True) or err_kind == "client_permanent":
            permanent_count += 1
            continue
        if err_kind == "uncertain_verify":
            # Per-issue comment pagination cap should not circuit-break unrelated healthy tasks in the batch.
            non_due_active += 1
            continue
        # Project-wide transient/rate-limit/network failure -> circuit break remaining replays this tick.
        circuit_broken = True
        remaining_selected = len(selected) - idx
        break

    remaining_total = non_due_active + overflow_due + remaining_selected + permanent_count
    return {
        "replayed": replayed,
        "closed_count": closed_count,
        "failed": failed,
        "circuit_broken": circuit_broken,
        "remaining": remaining_total,
        "permanent_errors": permanent_count,
    }


# ---------------------------------------------------------------------------
# 5. Pull synchronization & GoalCatalog reconciliation
# ---------------------------------------------------------------------------


def _index_tasks_by_issue_number(existing_tasks: list[TaskRecord]) -> dict[int, TaskRecord]:
    """Map GitHub issue numbers to TaskRecords, preferring semantic local tasks over legacy `gh-<N>`."""
    by_issue: dict[int, TaskRecord] = {}
    for t in existing_tasks:
        inum = linked_issue_number(t)
        if inum is None:
            continue
        prev = by_issue.get(inum)
        if prev is None or (prev.task_id == f"gh-{inum}" and t.task_id != f"gh-{inum}"):
            by_issue[inum] = t
    return by_issue


def _resolve_issue_dependencies(
    raw_meta_deps: tuple[str, ...] | list[str],
    task_id: str,
    existing_by_issue_num: dict[int, TaskRecord],
    live_dep_ids: set[str],
    *,
    full_open_snapshot: bool,
) -> tuple[str, ...]:
    """Rewrite legacy `gh-<N>` dependency references to bound local semantic task IDs when present."""
    mapped: list[str] = []
    for dep in raw_meta_deps:
        resolved = dep
        dep_num = _parse_legacy_gh_task_id(dep)
        if dep_num is not None and dep_num in existing_by_issue_num:
            resolved = existing_by_issue_num[dep_num].task_id
        if resolved != task_id and resolved not in mapped:
            mapped.append(resolved)
    raw_deps = tuple(mapped)
    return tuple(d for d in raw_deps if d in live_dep_ids) if full_open_snapshot else raw_deps


def _verify_active_issue_state(
    github: GitHubProvider,
    spec: ProjectSpec,
    issue_num: int,
    task_id: str,
    *,
    warning_label: str,
    sync_warnings: list[str],
) -> str | None:
    """Verify live GitHub state for an active (`claimed`/`verifying`) task; returns None on UnavailableError."""
    try:
        return github.get_issue(spec, issue_num).state
    except UnavailableError:
        sync_warnings.append(f"deferred {warning_label} for active task {task_id}: GitHub verification unavailable")
        return None


def _build_sync_issues_result(
    *,
    project_id: str,
    repository: str,
    fetched: int,
    complete_snapshot: bool,
    created: list[str],
    updated: list[str],
    completed: list[str],
    unchanged: int,
    stale_snapshot_skipped: int,
    preserved_local_drift: list[dict[str, Any]],
    warnings: list[str],
    replay_rep: dict[str, Any],
    not_modified: bool,
    rate_limit: dict[str, Any],
    github_counts: dict[str, Any] | None,
    goal_rep: dict[str, Any] | None,
    synced_at: float,
) -> dict[str, Any]:
    return {
        "project_id": project_id,
        "repository": repository,
        "fetched": fetched,
        "complete_snapshot": complete_snapshot,
        "created": created,
        "updated": updated,
        "completed": completed,
        "unchanged": unchanged,
        "stale_snapshot_skipped": stale_snapshot_skipped,
        "preserved_local_drift": preserved_local_drift,
        "warnings": warnings,
        "replayed_closures": replay_rep["replayed"],
        "pending_closures_remaining": replay_rep["remaining"],
        "not_modified": not_modified,
        "rate_limit": rate_limit,
        "github_counts": github_counts,
        "goal_alignment": goal_rep["reconciled"] if goal_rep else None,
        "synced_at": synced_at,
    }


def sync_issues_to_board(
    projects: ProjectRegistry,
    tasks: TaskBoard,
    github: GitHubProvider,
    project_id: str,
    *,
    state: str = "open",
    plugins: PluginRegistry | None = None,
    labels: tuple[str, ...] = (),
    max_pages: int = 5,
    now: float | None = None,
) -> dict[str, Any]:
    """Pull GitHub Issues into the project's TaskBoard with CAS body caching, drift protection & closure replay."""
    proj = projects.get(project_id)
    plugins = plugins or default_registry()

    def sync_task(method, *args, **kwargs):
        if kwargs.get("external_state") == "open":
            return method(project_id, *args, **kwargs)
        # An existing closed issue gets a metadata upsert followed by a separate close CAS.
        # If the row vanished, the upsert is a closed import and needs completion evidence.
        if kwargs.get("apply_external_close") is False:
            def require_snapshot(*_):
                raise CatalogChanged
            try:
                return method(project_id, *args, completion_resolver=require_snapshot, **kwargs)
            except CatalogChanged:
                pass

        for snapshot in catalog_snapshots(projects, project_id):
            def resolve(conn, board, spec, task):
                if not snapshot.matches(projects.get(project_id, conn=conn)):
                    raise CatalogChanged
                return completion_requirements(
                    conn, board, spec, task, plugins=plugins, catalog_loader=snapshot.catalog_loader,
                )

            try:
                return method(project_id, *args, completion_resolver=resolve, **kwargs)
            except CatalogChanged:
                # The board owns the transaction. Retry only after its context manager rolled back.
                continue

    fetch_started_at = time.time() if now is None else now
    pre_fetch_sync_gen: dict[str, int] = {
        t.task_id: int((t.context or {}).get("github_sync_generation") or 0)
        for t in tasks.list_tasks(project_id)
    }
    snap = github.list_issues_snapshot(proj.spec, state=state, labels=labels, max_pages=max_pages)
    issues = list(snap.issues)
    not_modified = bool(snap.all_not_modified)
    ts = time.time() if now is None else now

    # Full open-set snapshot strictly requires per-call pagination completeness (counted BEFORE PR filtering).
    full_open_snapshot = state == "open" and not labels and snap.complete
    existing_tasks = tasks.list_tasks(project_id)
    existing_by_id = {t.task_id: t for t in existing_tasks}
    existing_by_issue_num = _index_tasks_by_issue_number(existing_tasks)

    def _resolve_bound_task(issue_obj: Any) -> TaskRecord | None:
        bound = existing_by_issue_num.get(issue_obj.number)
        if bound is not None:
            return bound
        marker_tid = _extract_dcp_task_marker_task_id(str(issue_obj.body or ""), project_id)
        if marker_tid and marker_tid in existing_by_id:
            cand = existing_by_id[marker_tid]
            if linked_issue_number(cand) is None:
                return cand
        return None

    def _target_task_id_for_issue(issue_obj: Any) -> str:
        bound = _resolve_bound_task(issue_obj)
        return bound.task_id if bound is not None else f"gh-{issue_obj.number}"

    open_ids = {_target_task_id_for_issue(issue) for issue in issues if issue.state == "open"}

    # Check whether 304 fast-path is truly safe: prior open sync succeeded AND every open issue's body pin is healthy.
    last_open_kv = tasks.db.kv_get(project_id, "github_sync_meta", "last_open_ok")
    prior_open_ok = last_open_kv is not None and isinstance(last_open_kv[1], dict) and bool(last_open_kv[1].get("ok"))
    healthy_fetched_bodies = all(
        tasks.has_healthy_task_text(
            project_id,
            _target_task_id_for_issue(issue),
            "issue_body",
            expect_non_empty=bool((issue.body or "").strip()),
            expected_text=issue.body or "",
        )
        for issue in issues
        if issue.state == "open"
    )
    healthy_existing_bodies = all(
        tasks.has_healthy_task_text(project_id, t.task_id, "issue_body", expect_non_empty=True)
        for t in existing_tasks
        if t.state != "done" and (t.context or {}).get("issue_body_cas_sha256")
    )
    can_fast_path = (
        not_modified
        and full_open_snapshot
        and prior_open_ok
        and open_ids.issubset(existing_by_id.keys())
        and healthy_fetched_bodies
        and healthy_existing_bodies
    )

    if can_fast_path:
        replay_rep = replay_pending_github_closures(projects, tasks, github, project_id, now=ts)
        gh_counts = _refresh_github_issue_counts(
            projects, tasks, github, project_id, force=(replay_rep["closed_count"] > 0)
        )
        goal_rep = reconcile_goal_alignment(projects, tasks, project_id, now=ts, plugins=plugins)
        return _build_sync_issues_result(
            project_id=project_id,
            repository=proj.spec.repository_slug,
            fetched=len(issues),
            complete_snapshot=full_open_snapshot,
            created=[],
            updated=[],
            completed=[],
            unchanged=len(issues),
            stale_snapshot_skipped=0,
            preserved_local_drift=[],
            warnings=[],
            replay_rep=replay_rep,
            not_modified=True,
            rate_limit=github.rate_limit_snapshot(),
            github_counts=gh_counts,
            goal_rep=goal_rep,
            synced_at=ts,
        )

    sync_warnings: list[str] = []
    if state == "open" and not labels and not snap.complete:
        sync_warnings.append(
            f"pagination incomplete after {snap.pages_fetched} pages; skipped external-close reconciliation"
        )
    if not_modified and (not healthy_fetched_bodies or not healthy_existing_bodies):
        sync_warnings.append("304 fast-path skipped due to missing cached issue_body snapshot")
    if not_modified and not issues and any(
        t.state != "done" and _is_github_linked_source((t.context or {}).get("source"))
        for t in existing_tasks
    ):
        # Never treat a payload-less 304 fallback as an empty open set that closes existing issues.
        full_open_snapshot = False

    live_dep_ids = open_ids | {t.task_id for t in existing_tasks if t.state != "done"}
    known_task_ids = set(existing_by_id.keys()) | open_ids

    created: list[str] = []
    updated: list[str] = []
    completed: list[str] = []
    unchanged = 0
    stale_snapshot_skipped = 0
    preserved_local_drift: list[dict[str, Any]] = []
    had_deferred = False

    for issue in issues:
        meta = parse_issue_task_metadata(issue, known_task_ids=known_task_ids)
        bound_rec = _resolve_bound_task(issue)
        task_id = bound_rec.task_id if bound_rec is not None else f"gh-{issue.number}"
        is_bound_local = bound_rec is not None and bound_rec.task_id != f"gh-{issue.number}"
        effective_deps = _resolve_issue_dependencies(
            meta["depends_on"],
            task_id,
            existing_by_issue_num,
            live_dep_ids,
            full_open_snapshot=full_open_snapshot,
        )

        effective_ext_state = issue.state
        live_close_candidate: TaskRecord | None = None
        if issue.state == "closed" and task_id in existing_by_id:
            try:
                live_row = tasks.get(project_id, task_id)
            except Exception:
                live_row = None
            if live_row is not None and live_row.state != "done":
                if live_row.state in ("claimed", "verifying"):
                    verified_state = _verify_active_issue_state(
                        github,
                        proj.spec,
                        issue.number,
                        task_id,
                        warning_label="closed-issue state transition",
                        sync_warnings=sync_warnings,
                    )
                    if verified_state is None:
                        had_deferred = True
                        continue
                    effective_ext_state = verified_state
                if effective_ext_state == "closed":
                    live_close_candidate = live_row

        effective_source = (
            str(bound_rec.context.get("source") or "dcp_local_synced")
            if is_bound_local
            else "github_issue"
        )
        context_patch: dict[str, Any] = {
            "source": effective_source,
            "issue_number": issue.number,
            "issue_url": issue.html_url,
            "github_state": effective_ext_state,
            "labels": list(issue.labels),
            "assignees": list(issue.assignees),
            "checklist_progress": meta["checklist_progress"],
            "github_updated_at": issue.updated_at,
            "synced_at": ts,
        }
        effective_title = (
            issue.title[:300]
            if is_bound_local
            else f"#{issue.number} {issue.title}"[:300]
        )
        spec = TaskSpec(
            task_id=task_id,
            title=effective_title,
            priority=int(meta["priority"]),
            depends_on=effective_deps,
            owned_paths=tuple(meta["owned_paths"]),
            acceptance=tuple(meta["acceptance"]),
            context=context_patch,
        )
        upsert_meta: dict[str, Any] = {}
        _, action = sync_task(
            tasks.upsert_external_task,
            spec,
            external_state=effective_ext_state,
            issue_body=issue.body or "",
            apply_external_close=(live_close_candidate is None),
            explicit_clear_fields=frozenset(meta.get("explicit_clear_fields") or ()),
            expected_sync_generation=pre_fetch_sync_gen.get(task_id, 0),
            snapshot_fetched_at=(fetch_started_at if now is None else None),
            out_meta=upsert_meta,
            now=ts,
        )
        is_stale_skipped = bool(upsert_meta.get("stale_snapshot_skipped")) or action == "stale_skipped"
        if is_stale_skipped:
            stale_snapshot_skipped += 1
            had_deferred = True
        elif live_close_candidate is not None:
            _, close_act = sync_task(
                tasks.reconcile_external_close,
                task_id,
                expected_state=live_close_candidate.state,
                expected_claim_token=live_close_candidate.claim_token,
                summary={"closed_externally_on_github": True, "synced_at": ts},
                now=ts,
            )
            if close_act in ("state_changed", "delivery_protected"):
                sync_warnings.append(f"deferred closed-issue sync for {task_id}: {close_act}")
                had_deferred = True
            elif close_act == "completed":
                action = "completed"
            elif close_act == "awaiting_acceptance" and action == "unchanged":
                action = "updated"
        if upsert_meta.get("preserved_drift_fields"):
            preserved_local_drift.append(
                {"task_id": task_id, "fields": list(upsert_meta["preserved_drift_fields"])}
            )
        for w in upsert_meta.get("warnings") or ():
            sync_warnings.append(str(w))

        if action == "created":
            created.append(task_id)
        elif action == "updated":
            updated.append(task_id)
        elif action == "completed":
            completed.append(task_id)
        else:
            unchanged += 1

    # Reconcile externally closed GitHub issues that vanished from the verified complete open set.
    if full_open_snapshot:
        for tid in list(existing_by_id.keys()):
            if tid in open_ids:
                continue
            try:
                live_t = tasks.get(project_id, tid)
            except Exception:
                continue
            if live_t.state == "done" or not _is_github_linked_source(live_t.context.get("source")):
                continue
            if live_t.context.get("reopened_locally") or (
                live_t.context.get("github_state") == "closed"
                and not live_t.context.get("decision_id")
                and (live_t.context.get("rework_priority") or live_t.state == "escalated")
            ):
                continue
            issue_num = linked_issue_number(live_t)
            # For active leased tasks (`claimed`/`verifying`), verify live GitHub closure on multi-page pulls
            # before releasing leases, then CAS on live `(state, claim_token)`.
            if live_t.state in ("claimed", "verifying") and issue_num is not None and snap.pages_fetched > 1:
                verified_state = _verify_active_issue_state(
                    github,
                    proj.spec,
                    issue_num,
                    tid,
                    warning_label="external-close check",
                    sync_warnings=sync_warnings,
                )
                if verified_state is None:
                    had_deferred = True
                    continue
                if verified_state != "closed":
                    continue
            _, close_action = sync_task(
                tasks.reconcile_external_close,
                tid,
                expected_state=live_t.state,
                expected_claim_token=live_t.claim_token,
                summary={"closed_externally_on_github": True, "synced_at": ts},
                now=ts,
            )
            if close_action in ("state_changed", "delivery_protected"):
                sync_warnings.append(f"deferred external-close for {tid}: {close_action}")
                had_deferred = True
            elif close_action == "completed":
                completed.append(tid)

    if full_open_snapshot and not had_deferred:
        tasks.db.kv_cas_put(project_id, "github_sync_meta", "last_open_ok", {"ok": True, "synced_at": ts}, now=ts)
    elif had_deferred:
        tasks.db.kv_cas_put(project_id, "github_sync_meta", "last_open_ok", {"ok": False, "synced_at": ts}, now=ts)

    replay_rep = replay_pending_github_closures(projects, tasks, github, project_id, now=ts)
    gh_counts = _refresh_github_issue_counts(
        projects,
        tasks,
        github,
        project_id,
        force=(not not_modified) or (replay_rep["closed_count"] > 0),
    )
    goal_rep = reconcile_goal_alignment(projects, tasks, project_id, now=ts, plugins=plugins)
    return _build_sync_issues_result(
        project_id=project_id,
        repository=proj.spec.repository_slug,
        fetched=len(issues),
        complete_snapshot=full_open_snapshot,
        created=created,
        updated=updated,
        completed=completed,
        unchanged=unchanged,
        stale_snapshot_skipped=stale_snapshot_skipped,
        preserved_local_drift=preserved_local_drift,
        warnings=sync_warnings,
        replay_rep=replay_rep,
        not_modified=False,
        rate_limit=github.rate_limit_snapshot(),
        github_counts=gh_counts,
        goal_rep=goal_rep,
        synced_at=ts,
    )


# ---------------------------------------------------------------------------
# 6. Local-First outbound sync & governance audit comments
# ---------------------------------------------------------------------------


def build_github_drift_warning(task: TaskRecord, diff: dict[str, Any]) -> str | None:
    """Return an explicit drift warning when GitHub-synced fields are edited locally without syncing back."""
    issue_num = linked_issue_number(task)
    if issue_num is None:
        return None
    touched = sorted(k for k in diff if k in _GITHUB_SYNCED_TASK_FIELDS)
    if not touched:
        return None
    fields_str = ", ".join(touched)
    return (
        f"task '{task.task_id}' is bound to GitHub Issue #{issue_num}; local changes to [{fields_str}] "
        f"were not pushed to GitHub (protected from pull overwrite until synced with `--sync-github` "
        f"or updated on Issue #{issue_num})."
    )


def _collect_github_writeback_fields(
    task: TaskRecord,
    *,
    diff: dict[str, Any] | None,
    fields_to_sync: set[str] | frozenset[str] | None,
) -> tuple[int, list[str]]:
    """Combine accumulated un-synced `local_edit_drift` fields with explicit update fields."""
    drift = task.context.get("local_edit_drift")
    drift_rev = int(drift.get("revision") or 0) if isinstance(drift, dict) else 0
    cand_fields: set[str] = set()
    if isinstance(drift, dict) and not drift.get("synced_to_github"):
        cand_fields |= {str(f) for f in (drift.get("fields") or ()) if str(f) in _GITHUB_SYNCED_TASK_FIELDS}
    if diff:
        cand_fields |= {k for k in diff if k in _GITHUB_SYNCED_TASK_FIELDS}
    if fields_to_sync:
        cand_fields |= {k for k in fields_to_sync if k in _GITHUB_SYNCED_TASK_FIELDS}
    return drift_rev, sorted(cand_fields)


def sync_task_update_to_github(
    projects: ProjectRegistry,
    tasks: TaskBoard,
    github: GitHubProvider,
    project_id: str,
    task_id: str,
    *,
    diff: dict[str, Any] | None = None,
    fields_to_sync: set[str] | frozenset[str] | None = None,
    actor: str = "local",
    reason: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Push audited TaskBoard content edits (and any accumulated drift fields) back to the linked GitHub Issue."""
    with _writeback_lock_for(project_id, task_id):
        proj = projects.get(project_id)
        gh_policy = resolve_github_sync_policy(proj.spec)
        if not gh_policy["enabled"]:
            return {"synced": False, "reason": "github_sync_disabled", "task_id": task_id}
        task = tasks.get(project_id, task_id)
        issue_num = linked_issue_number(task)
        if issue_num is None:
            return {"synced": False, "reason": "no_linked_issue", "task_id": task_id}

        drift_rev, touched = _collect_github_writeback_fields(
            task, diff=diff, fields_to_sync=fields_to_sync
        )
        if not touched:
            return {"synced": False, "reason": "no_github_fields_changed", "task_id": task_id, "issue_number": issue_num}

        touched_set = set(touched)
        remote = github.get_issue(proj.spec, issue_num)

        new_title: str | None = None
        if "title" in touched_set:
            cand_title = _strip_issue_prefix_from_title(task.title, issue_num)
            if cand_title != remote.title:
                new_title = cand_title

        new_body: str | None = None
        if touched_set & {"priority", "depends_on", "owned_paths", "acceptance", "description"}:
            desc_text: str | None = None
            if "description" in touched_set:
                desc_info = tasks.read_task_text(project_id, task_id, "description")
                if desc_info.get("status") == "missing_cas":
                    raise UnavailableError(f"missing description snapshot for {task_id}")
                desc_text = str(desc_info.get("text") or "")
            patched_body = _patch_issue_body_from_task(
                remote.body,
                task,
                touched_set,
                project_id=project_id,
                description_text=desc_text,
            )
            if patched_body != remote.body:
                new_body = patched_body

        new_labels: list[str] | None = None
        if "labels" in touched_set:
            local_labels = _normalize_task_labels(task.context.get("labels"))
            if local_labels != list(remote.labels):
                new_labels = local_labels

        upd_res: dict[str, Any] = {"number": issue_num, "updated": False}
        issue_mutated = new_title is not None or new_body is not None or new_labels is not None
        if issue_mutated:
            upd_res = github.update_issue(
                proj.spec,
                issue_num,
                title=new_title,
                body=new_body,
                labels=new_labels,
            )

        # Clear drift immediately once update_issue succeeds so a subsequent comment hiccup
        # never leaves drift stale or triggers duplicate issue mutations/comments on retry.
        ts = time.time() if now is None else now
        effective_body = upd_res.get("body") if isinstance(upd_res.get("body"), str) else (
            new_body if new_body is not None else remote.body
        )
        tasks.clear_github_drift_fields(
            project_id,
            task_id,
            synced_fields=touched,
            max_revision=drift_rev,
            github_updated_at=upd_res.get("updated_at") or remote.updated_at,
            issue_body=effective_body,
            now=ts,
        )

        comment_res: dict[str, Any] | None = None
        comment_warning: str | None = None
        if issue_mutated or (isinstance(reason, str) and reason.strip()):
            upd_marker = f"<!-- dcp-update:{project_id}:{task_id}:rev-{int(drift_rev)} -->"
            try:
                comment_res = github.comment_issue(
                    proj.spec,
                    issue_num,
                    _format_task_update_comment(
                        task.task_id,
                        touched,
                        actor=actor,
                        reason=reason,
                        update_marker=upd_marker,
                    ),
                )
            except UnavailableError as exc:
                comment_warning = f"GitHub issue updated, but audit comment failed: {exc}"

        return {
            "synced": True,
            "task_id": task_id,
            "issue_number": issue_num,
            "updated_fields": touched,
            "github_result": upd_res,
            "comment": comment_res,
            **({"comment_warning": comment_warning} if comment_warning else {}),
        }


def pending_issue_create_due(task: TaskRecord, now: float) -> bool:
    drift = task.context.get("local_edit_drift") or {}
    if not isinstance(drift, dict) or not drift.get("pending_issue_create") or not drift.get("create_retryable", True):
        return False
    if linked_issue_number(task) is not None:
        return False
    attempts = int(drift.get("create_attempts") or 1)
    return now >= float(drift.get("last_error_at") or 0) + _backoff_seconds(attempts)


def replay_pending_issue_creates(
    projects: ProjectRegistry, tasks: TaskBoard, github: GitHubProvider, project_id: str, *, min_remaining: int,
) -> None:
    now = time.time()
    due = [task for task in tasks.list_tasks(project_id) if pending_issue_create_due(task, now)]
    due.sort(key=lambda task: task.context["local_edit_drift"].get("last_error_at", 0))
    for task in due[:20]:
        if not github.can_background_poll(min_remaining=min_remaining):
            break
        create_github_issue_for_task(
            projects, tasks, github, project_id, task.task_id, actor="worker", pending_only=True
        )


def create_github_issue_for_task(
    projects: ProjectRegistry,
    tasks: TaskBoard,
    github: GitHubProvider,
    project_id: str,
    task_id: str,
    *,
    actor: str | None = None,
    now: float | None = None,
    pending_only: bool = False,
) -> dict[str, Any]:
    """Create a linked GitHub Issue for a local DCP task (Local-First: never fails local creation on GitHub error)."""
    result = _create_and_bind_issue(projects, tasks, github, project_id, task_id, actor=actor,
                                    now=now, pending_only=pending_only)
    if (result.get("created") or result.get("recovered_existing")) and tasks.get(
        project_id, task_id
    ).context.get("local_edit_drift"):
        try:
            result["followup_sync"] = sync_task_update_to_github(
                projects, tasks, github, project_id, task_id, actor=actor or "local", now=now,
            )
        except UnavailableError as exc:
            tasks.record_github_drift_error(project_id, task_id, error=str(exc), now=now)
            result["warnings"].append(str(exc))
    return result


def _create_and_bind_issue(
    projects: ProjectRegistry,
    tasks: TaskBoard,
    github: GitHubProvider,
    project_id: str,
    task_id: str,
    *,
    actor: str | None = None,
    now: float | None = None,
    pending_only: bool = False,
) -> dict[str, Any]:
    """Create a linked GitHub Issue for a local DCP task (Local-First: never fails local creation on GitHub error)."""
    with _writeback_lock_for(project_id, task_id):
        proj = projects.get(project_id)
        ts = time.time() if now is None else now
        clean_actor = str(actor or "local").strip() or "local"
        with tasks.db.write() as conn:
            task = tasks.get(project_id, task_id, conn=conn)
            if pending_only and not pending_issue_create_due(task, ts):
                return {"synced": False, "reason": "no_due_create"}

            existing_num = linked_issue_number(task)
            if existing_num is not None:
                return {
                    "synced": True,
                    "already_linked": True,
                    "task_id": task.task_id,
                    "issue_number": existing_num,
                    "issue_url": task.context.get("issue_url") or "",
                    "warnings": [],
                }

            gh_policy = resolve_github_sync_policy(proj.spec)
            if not gh_policy["enabled"]:
                warn = f"task '{task.task_id}' was created locally; skipped GitHub Issue creation because GitHub sync is disabled for project '{project_id}'."
                reason = "non_github_provider" if proj.spec.provider != "github" else "github_sync_disabled"
                return {"synced": False, "reason": reason, "task_id": task.task_id, "warnings": [warn]}

            previous = task.context.get("issue_create_claim") or {}
            if previous.get("expires_at", 0) > ts:
                return {"synced": False, "reason": "issue_create_in_flight", "warnings": []}
            drift = dict(task.context.get("local_edit_drift") or {})
            unattempted = drift.pop("create_unattempted", False)
            retry = previous or task.context.get("github_create_snapshot") or (
                drift.get("pending_issue_create") and not unattempted)
            if not drift.get("pending_issue_create"):
                drift.update(pending_issue_create=True, first_create_attempt_at=ts, last_error_at=ts)
            token = uuid.uuid4().hex
            task = tasks.update_task_context(project_id, task_id, {
                "issue_create_claim": {"token": token, "claimed_at": ts, "expires_at": ts + 300},
                "local_edit_drift": drift,
            }, now=ts, conn=conn)
        desc_info = tasks.read_task_text(project_id, task_id, "description")
        if desc_info.get("status") == "missing_cas":
            err = f"description CAS blob missing for task '{task.task_id}'; refusing to publish blank GitHub Issue"
            tasks.mark_github_create_drift(project_id, task_id, error=err, actor=clean_actor,
                                           retryable=False, claim_token=token, now=now)
            return {"synced": False, "error": err, "warnings": [err]}
        sent_snapshot = github_create_snapshot(task)
        sent_snapshot["description"] = desc_info.get("cas_sha256") if desc_info.get("text") else None
        issue_body = _format_issue_body_from_task(project_id, task, description=str(desc_info.get("text") or ""))
        labels = tuple(_normalize_task_labels(task.context.get("labels")))

        # Idempotent create-then-bind crash recovery: before creating a new GitHub Issue,
        # check whether a previous attempt already created an issue carrying our `dcp-task` marker.
        earliest_attempt = None
        if retry:
            drift = task.context["local_edit_drift"]
            earliest_attempt = float(drift.get("first_create_attempt_at") or task.created_at)
        try:
            recovered = _find_existing_remote_issue_by_marker(
                proj.spec, github, project_id, task.task_id, earliest_attempt=earliest_attempt
            )
        except UnavailableError as exc:
            tasks.mark_github_create_drift(project_id, task_id, error=str(exc), actor=clean_actor,
                                           retryable=exc.retryable, claim_token=token, now=now)
            return {"synced": False, "error": str(exc), "warnings": [str(exc)]}
        if recovered is not None:
            rec_num = int(recovered.number)
            bound_by_num = _index_tasks_by_issue_number(tasks.list_tasks(project_id))
            other_owner = bound_by_num.get(rec_num)
            if other_owner is not None and other_owner.task_id != task.task_id:
                error = f"issue {rec_num} carrying task marker already belongs to {other_owner.task_id}"
                tasks.mark_github_create_drift(project_id, task_id, error=error, actor=clean_actor,
                                               retryable=False, claim_token=token, now=now)
                return {"synced": False, "error": error, "warnings": [error]}
            rec_url = str(getattr(recovered, "html_url", "") or "")
            rec_state = str(getattr(recovered, "state", "open") or "open").lower()
            rec_body = str(recovered.body or "")
            snapshot = task.context.get("github_create_snapshot")
            if snapshot is None:
                # Legacy creates have no persisted snapshot. Compare to the recovered Issue.
                meta = parse_issue_task_metadata(recovered)
                snapshot = {field: sha256_json(meta[field]) for field in
                            ("priority", "depends_on", "owned_paths", "acceptance")}
                # DCP create bodies place the free-form description before the metadata
                # block. Older marker-only issues can omit that block entirely.
                prose = _DCP_TASK_MARKER_RE.sub("", rec_body).strip()
                priority_lines = list(_PRIORITY_LINE_RE.finditer(prose))
                if priority_lines:
                    prose = prose[:priority_lines[-1].start()].strip()
                snapshot.update(
                    title=sha256_json(recovered.title), labels=sha256_json(sorted(recovered.labels)),
                    description=sha256_bytes(prose.encode()) if prose else None,
                )
            tasks.bind_github_issue(
                project_id,
                task_id,
                issue_number=rec_num,
                claim_token=token,
                sent_snapshot=snapshot,
                issue_url=rec_url,
                github_state=rec_state,
                source="dcp_local_synced",
                github_updated_at=getattr(recovered, "updated_at", None),
                issue_body=rec_body,
                actor=clean_actor,
                now=now,
            )
            return {
                "synced": True,
                "created": False,
                "recovered_existing": True,
                "task_id": task.task_id,
                "issue_number": rec_num,
                "issue_url": rec_url,
                "github_state": rec_state,
                "warnings": [],
            }

        tasks.prepare_issue_post(project_id, task_id, token, sent_snapshot, now=time.time() if now is None else now)
        try:
            created = github.create_issue(
                proj.spec,
                title=task.title,
                body=issue_body,
                labels=labels,
            )
        except UnavailableError as exc:
            err_kind, retryable = _extract_unavailable_error_meta(exc)
            tasks.mark_github_create_drift(
                project_id,
                task_id,
                error=str(exc),
                retryable=retryable,
                claim_token=token,
                actor=clean_actor,
                now=now,
            )
            warn = (
                f"task '{task.task_id}' was created locally, but GitHub Issue sync failed ({exc}); "
                f"marked with local_edit_drift for follow-up sync."
            )
            return {
                "synced": False,
                "task_id": task.task_id,
                "error_kind": err_kind,
                "retryable": retryable,
                "error": str(exc),
                "warnings": [warn],
            }

        issue_num = int(created["number"])
        issue_url = str(created.get("html_url") or "")
        effective_body = created.get("body") if isinstance(created.get("body"), str) else issue_body
        tasks.bind_github_issue(
            project_id,
            task_id,
            issue_number=issue_num,
            claim_token=token,
            sent_snapshot=sent_snapshot,
            issue_url=issue_url,
            github_state=str(created.get("state") or "open").lower(),
            source="dcp_local_synced",
            github_updated_at=created.get("updated_at"),
            issue_body=effective_body,
            actor=clean_actor,
            now=now,
        )
        return {
            "synced": True,
            "created": True,
            "task_id": task.task_id,
            "issue_number": issue_num,
            "issue_url": issue_url,
            "github_state": str(created.get("state") or "open").lower(),
            "github_result": created,
            "warnings": [],
        }


def comment_catalog_governance_on_issues(
    spec: ProjectSpec,
    github: GitHubProvider,
    *,
    commit_sha: str,
    reason: str,
    actor: str,
    diff_summary: dict[str, Any],
    max_issues: int = 25,
) -> dict[str, Any]:
    """Optionally post structured audit comments on GitHub Issues affected by a catalog governance land."""
    raw_issues = [int(i) for i in (diff_summary.get("affected_issues") or []) if _is_positive_issue_number(i)]
    per_issue = diff_summary.get("per_issue_changes") if isinstance(diff_summary.get("per_issue_changes"), dict) else {}
    cap = max(1, min(int(max_issues), 100))
    selected = raw_issues[:cap]
    skipped = raw_issues[cap:]
    commented: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    for issue_num in selected:
        bullets = [str(b) for b in (per_issue.get(str(issue_num)) or []) if str(b).strip()]
        body = _format_catalog_governance_comment(
            commit_sha=commit_sha,
            actor=actor,
            reason=reason,
            diff_summary=diff_summary,
            bullets=bullets,
        )
        try:
            res = github.comment_issue(spec, issue_num, body)
            commented.append({"issue_number": issue_num, "comment_id": res.get("id"), "html_url": res.get("html_url")})
        except UnavailableError as exc:
            failed.append({"issue_number": issue_num, "error": str(exc)[:240]})

    return {
        "requested": len(raw_issues),
        "commented": commented,
        "failed": failed,
        "skipped": skipped,
    }
