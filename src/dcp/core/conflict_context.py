"""Bidirectional task contract context for parallel merge and integration conflicts.

Resolves intervening commits between `merge-base(live_base, candidate)` and `live_base`
and maps them to DCP task contracts (title, acceptance criteria, delivered paths, summary)
so the submitting author can reconcile both tasks' requirements rather than guessing from
raw Git conflict markers.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
import re
import subprocess
from typing import Any

from .schema import canonical_text, check_git_sha, loads_strict_json

CONFLICT_ERROR_CODES: frozenset[str] = frozenset({
    "merge_conflict",
    "integration_check_failed",
    "requires_rebase",
    "base_branch_moved",
})

_MAX_COMMITS_SCAN = 32
_MAX_TASKS = 6
_MAX_COMMITS = 6
_MAX_ACS_PER_TASK = 6
_MAX_PATHS_PER_TASK = 16
_MAX_PAYLOAD_BYTES = 6144
_TASK_ID_TOKEN_RE = re.compile(r"\b([A-Za-z][A-Za-z0-9_-]{1,20}-\d+)\b")

RESOLUTION_GUIDANCE = (
    "Inspect both your task's acceptance criteria and each intervening task's contract below. "
    "Integrate compatible behavior from both sides against the latest target in the original worktree, "
    "rerun affected checks, and submit a new commit under the active claim. "
    "Escalate via `dcp task escalate` with both contracts if the requirements genuinely contradict."
)


def _git_output(repo: Path, *args: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def _scrub(text: str, secrets: Sequence[str], *, limit: int) -> str:
    cleaned = str(text or "").strip()
    for secret in secrets:
        if secret and secret in cleaned:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    if len(cleaned) > limit:
        return cleaned[: max(0, limit - 1)].rstrip() + "…"
    return cleaned


def _intervening_commits(repo: Path, live_base: str, candidate_head: str) -> tuple[str | None, list[tuple[str, str]]]:
    mb_out = _git_output(repo, "merge-base", "--end-of-options", live_base, candidate_head)
    if not mb_out:
        return None, []
    try:
        merge_base = check_git_sha(mb_out.strip(), "merge-base")
    except Exception:
        return None, []
    if merge_base == live_base:
        return merge_base, []
    log_out = _git_output(
        repo,
        "log",
        "--first-parent",
        f"-n{_MAX_COMMITS_SCAN}",
        "--pretty=format:%H%x1f%s",
        f"{merge_base}..{live_base}",
    )
    if not log_out:
        return merge_base, []
    commits: list[tuple[str, str]] = []
    for line in log_out.splitlines():
        if "\x1f" not in line:
            continue
        sha, subj = line.split("\x1f", 1)
        sha = sha.strip()
        if re.fullmatch(r"[0-9a-f]{40}", sha):
            commits.append((sha, subj.strip()))
    return merge_base, commits


def _extract_delivered_paths(ctx: Mapping[str, Any], owned_paths: Sequence[str]) -> list[str]:
    comp = ctx.get("completion_summary") if isinstance(ctx.get("completion_summary"), Mapping) else {}
    for key in ("delivered_paths", "changed_files", "paths"):
        raw = comp.get(key)
        if isinstance(raw, (list, tuple)) and raw:
            return [str(p) for p in raw if isinstance(p, str) and p.strip()][:_MAX_PATHS_PER_TASK]
    return [str(p) for p in owned_paths if isinstance(p, str) and p.strip()][:_MAX_PATHS_PER_TASK]


def _extract_summary(ctx: Mapping[str, Any], secrets: Sequence[str]) -> str | None:
    comp = ctx.get("completion_summary") if isinstance(ctx.get("completion_summary"), Mapping) else {}
    for key in ("summary", "note", "commit_subject"):
        val = comp.get(key)
        if isinstance(val, str) and val.strip():
            return _scrub(val, secrets, limit=240)
    excerpt = ctx.get("description_excerpt")
    if isinstance(excerpt, str) and excerpt.strip():
        return _scrub(excerpt, secrets, limit=240)
    return None


def _match_tasks_for_commits(
    db: Any,
    project_id: str,
    commits: Sequence[tuple[str, str]],
    *,
    exclude_task_id: str | None,
    conflict_paths: Iterable[str],
    secrets: Sequence[str],
) -> tuple[list[dict[str, Any]], list[dict[str, str]], bool]:
    sha_set = {sha for sha, _ in commits}
    subject_tokens: dict[str, list[str]] = {}
    for sha, subj in commits:
        found = [m.group(1) for m in _TASK_ID_TOKEN_RE.finditer(subj)]
        if found:
            subject_tokens[sha] = found

    by_sha: dict[str, dict[str, Any]] = {}
    by_tid: dict[str, dict[str, Any]] = {}
    with db.read() as conn:
        rows = conn.execute(
            "SELECT task_id, title, state, owned_paths_json, acceptance_json, context_json "
            "FROM tasks WHERE project_id = ? AND state IN ('done', 'awaiting_acceptance') "
            "ORDER BY updated_at DESC LIMIT 256",
            (project_id,),
        ).fetchall()

    for row in rows:
        tid = str(row["task_id"])
        if exclude_task_id and tid == exclude_task_id:
            continue
        ctx = loads_strict_json(row["context_json"])
        owned = loads_strict_json(row["owned_paths_json"])
        acs = loads_strict_json(row["acceptance_json"])
        record = {
            "task_id": tid,
            "title": _scrub(str(row["title"] or ""), secrets, limit=160),
            "state": str(row["state"] or ""),
            "acceptance_criteria": [
                _scrub(str(c), secrets, limit=240)
                for c in acs[:_MAX_ACS_PER_TASK]
                if isinstance(c, str) and c.strip()
            ],
            "delivered_paths": _extract_delivered_paths(ctx, owned),
            "summary": _extract_summary(ctx, secrets),
        }
        by_tid[tid] = record
        comp = ctx.get("completion_summary") if isinstance(ctx.get("completion_summary"), Mapping) else {}
        matched_shas: set[str] = set()
        for candidate in (
            comp.get("commit_sha"),
            (ctx.get("delivery_fence") or {}).get("validated_merge_sha")
            if isinstance(ctx.get("delivery_fence"), Mapping)
            else None,
        ):
            if isinstance(candidate, str) and candidate in sha_set:
                matched_shas.add(candidate)
        for citem in ctx.get("recent_commits") or ():
            if isinstance(citem, Mapping):
                csha = citem.get("commit_sha") or citem.get("sha")
                if isinstance(csha, str) and csha in sha_set:
                    matched_shas.add(csha)
        for msha in matched_shas:
            by_sha.setdefault(msha, record)

    conflict_set = {str(p).strip() for p in conflict_paths if isinstance(p, str) and p.strip()}
    matched_tasks: list[dict[str, Any]] = []
    seen_tids: set[str] = set()
    unmatched_commits: list[dict[str, str]] = []

    for sha, subj in commits:
        rec = by_sha.get(sha)
        if rec is None:
            for tok in subject_tokens.get(sha, ()):
                if tok in by_tid:
                    rec = by_tid[tok]
                    break
        if rec is not None:
            if rec["task_id"] not in seen_tids:
                seen_tids.add(rec["task_id"])
                overlaps = bool(conflict_set and (set(rec["delivered_paths"]) & conflict_set))
                entry = {
                    **rec,
                    "commit_sha": sha,
                    "overlaps_conflict_paths": overlaps,
                }
                if entry["summary"] is None:
                    entry.pop("summary", None)
                matched_tasks.append(entry)
        else:
            unmatched_commits.append({
                "commit_sha": sha,
                "subject": _scrub(subj, secrets, limit=160),
            })

    # Prioritize tasks whose delivered paths directly intersect the conflict paths.
    matched_tasks.sort(key=lambda item: (not item.get("overlaps_conflict_paths"),))

    selected_tasks: list[dict[str, Any]] = []
    truncated = len(matched_tasks) > _MAX_TASKS or len(unmatched_commits) > _MAX_COMMITS
    for item in matched_tasks[:_MAX_TASKS]:
        candidate = [*selected_tasks, item]
        if len(canonical_text(candidate).encode("utf-8")) > _MAX_PAYLOAD_BYTES and selected_tasks:
            truncated = True
            break
        selected_tasks.append(item)
    selected_commits = unmatched_commits[:_MAX_COMMITS]
    return selected_tasks, selected_commits, truncated


def build_conflict_context(
    db: Any,
    project_id: str,
    *,
    repo_path: str | Path | None,
    live_base_sha: str | None,
    candidate_head_sha: str | None,
    exclude_task_id: str | None = None,
    conflict_paths: Iterable[str] = (),
    secret_tokens: Iterable[str | None] = (),
) -> dict[str, Any] | None:
    """Build bounded bidirectional conflict context from intervening commits on the live target."""
    if not repo_path or not live_base_sha or not candidate_head_sha:
        return None
    if not (re.fullmatch(r"[0-9a-f]{40}", str(live_base_sha)) and re.fullmatch(r"[0-9a-f]{40}", str(candidate_head_sha))):
        return None
    repo = Path(repo_path)
    if not repo.exists():
        return None
    merge_base, commits = _intervening_commits(repo, str(live_base_sha), str(candidate_head_sha))
    if not commits:
        return None
    secrets = tuple(s for s in secret_tokens if isinstance(s, str) and s)
    tasks, unmatched, truncated = _match_tasks_for_commits(
        db,
        project_id,
        commits,
        exclude_task_id=exclude_task_id,
        conflict_paths=conflict_paths,
        secrets=secrets,
    )
    if not tasks and not unmatched:
        return None
    out: dict[str, Any] = {
        "merge_base_sha": merge_base,
        "live_base_sha": str(live_base_sha),
        "candidate_head_sha": str(candidate_head_sha),
        "intervening_tasks": tasks,
        "intervening_commits": unmatched,
        "truncated": truncated,
        "resolution_guidance": RESOLUTION_GUIDANCE,
    }
    raw = canonical_text(out)
    if any(secret in raw for secret in secrets):
        return None
    return out


def compact_recovery_tasks(conflict_context: Mapping[str, Any] | None, *, secret_tokens: Iterable[str | None] = ()) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Extract a size-bounded subset of intervening tasks/commits safe for inbox notices."""
    if not isinstance(conflict_context, Mapping):
        return [], []
    secrets = tuple(s for s in secret_tokens if isinstance(s, str) and s)
    tasks: list[dict[str, Any]] = []
    for raw in (conflict_context.get("intervening_tasks") or ())[:4]:
        if not isinstance(raw, Mapping) or not raw.get("task_id"):
            continue
        item: dict[str, Any] = {
            "task_id": str(raw["task_id"]),
            "title": _scrub(str(raw.get("title") or ""), secrets, limit=120),
            "commit_sha": str(raw.get("commit_sha") or "")[:40],
            "acceptance_criteria": [
                _scrub(str(c), secrets, limit=180)
                for c in (raw.get("acceptance_criteria") or ())[:4]
                if isinstance(c, str) and c.strip()
            ],
            "delivered_paths": [str(p) for p in (raw.get("delivered_paths") or ())[:8] if isinstance(p, str)],
        }
        if raw.get("summary"):
            item["summary"] = _scrub(str(raw["summary"]), secrets, limit=180)
        if len(canonical_text([*tasks, item]).encode("utf-8")) > 3072 and tasks:
            break
        tasks.append(item)
    commits: list[dict[str, str]] = []
    for raw in (conflict_context.get("intervening_commits") or ())[:4]:
        if isinstance(raw, Mapping) and raw.get("commit_sha"):
            commits.append({
                "commit_sha": str(raw["commit_sha"])[:40],
                "subject": _scrub(str(raw.get("subject") or ""), secrets, limit=120),
            })
    return tasks, commits


def latest_delivery_conflict(conn: Any, db: Any, project_id: str, task: Any) -> dict[str, Any] | None:
    """Return active delivery conflict context if the latest deliver op for this claim failed on conflict.

    Clears automatically once a newer deliver op is queued, running, succeeded, or belongs
    to a different claim generation.
    """
    if getattr(task, "state", None) != "claimed" or not getattr(task, "claim_token", None):
        return None
    owner_gen = (getattr(task, "context", None) or {}).get("owner_gen")
    rows = conn.execute(
        "SELECT operation_id, state, payload_inline, payload_cas_sha256, result_inline, result_cas_sha256 "
        "FROM operations WHERE project_id = ? AND kind = 'deliver' "
        "AND (json_extract(payload_inline, '$.task_id') = ? OR payload_cas_sha256 IS NOT NULL) "
        "ORDER BY rowid DESC LIMIT 20",
        (project_id, task.task_id),
    ).fetchall()
    for row in rows:
        payload = db.unpack_json(row["payload_inline"], row["payload_cas_sha256"])
        if not isinstance(payload, Mapping) or payload.get("task_id") != task.task_id:
            continue
        if owner_gen is not None and payload.get("expected_owner_gen") not in (None, owner_gen):
            continue
        # Only the latest deliver operation for this claim generation governs active conflict state.
        if row["state"] != "failed":
            return None
        result = db.unpack_json(row["result_inline"], row["result_cas_sha256"]) if (
            row["result_inline"] is not None or row["result_cas_sha256"] is not None
        ) else None
        if not isinstance(result, Mapping) or result.get("delivered") is not False:
            return None
        code = str(result.get("error_code") or "")
        if code not in CONFLICT_ERROR_CODES:
            return None
        cc = result.get("conflict_context")
        conflict_paths = list(result.get("conflict_paths") or ())
        if not isinstance(cc, Mapping) and not conflict_paths:
            return None
        out: dict[str, Any] = {
            "operation_id": str(row["operation_id"]),
            "error_code": code,
            "base_sha": result.get("base_sha"),
            "commit_sha": result.get("commit_sha") or payload.get("commit_sha"),
            "conflict_paths": conflict_paths[:16],
        }
        if isinstance(cc, Mapping):
            out.update({
                "merge_base_sha": cc.get("merge_base_sha"),
                "intervening_tasks": list(cc.get("intervening_tasks") or ()),
                "intervening_commits": list(cc.get("intervening_commits") or ()),
                "truncated": bool(cc.get("truncated")),
                "resolution_guidance": cc.get("resolution_guidance") or RESOLUTION_GUIDANCE,
            })
        else:
            out["resolution_guidance"] = RESOLUTION_GUIDANCE
        return out
    return None


__all__ = [
    "CONFLICT_ERROR_CODES",
    "RESOLUTION_GUIDANCE",
    "build_conflict_context",
    "compact_recovery_tasks",
    "latest_delivery_conflict",
]
