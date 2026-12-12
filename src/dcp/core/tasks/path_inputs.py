"""Separate advisory path inputs from immutable candidate and delivery evidence.

A complete *plan* is still a plan. Neither a path hint nor a reservation attests
what Git changed. Incomplete summaries are useful for diagnostics, never for
excluding a check. Callers making policy decisions must require verified evidence.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from time import time
from typing import Any, Literal

from ..errors import ValidationError
from ..schema import check_git_sha, check_safe_relpath, require
from .models import TaskRecord, get_task_spec_rev, normalize_owned_paths

TaskInput = TaskRecord | Mapping[str, Any]


@dataclass(frozen=True)
class PathEvidence:
    source: Literal["plan", "reservation", "opening", "candidate", "delivery"]
    paths: tuple[str, ...]
    status: Literal["complete", "missing", "partial", "stale"] = "complete"
    base_sha: str | None = None
    commit_sha: str | None = None
    spec_rev: int | None = None
    entrypoints: tuple[str, ...] = ()
    verified: bool = False

    @property
    def complete(self) -> bool:
        return self.status == "complete"

    def as_dict(self, *, include_paths: bool = True) -> dict[str, Any]:
        """Compact provenance for previews, full data for diagnostics."""
        data = dict(version=1, source=self.source, status=self.status, verified=self.verified)
        for name in ("base_sha", "commit_sha", "spec_rev"):
            if (value := getattr(self, name)) is not None:
                data[name] = value
        if include_paths:
            data["paths"] = list(self.paths)
            if self.entrypoints:
                data["entrypoints"] = list(self.entrypoints)
        return data


def planned_paths(task: TaskInput) -> PathEvidence:
    """A release receipt can have fewer owned_paths than the saved plan."""
    if isinstance(task, TaskRecord):
        return PathEvidence("plan", task.planned_paths, spec_rev=get_task_spec_rev(task.context))
    raw = task.get("delivery_scope")
    if raw is None:
        raw = task.get("paths", task.get("owned_paths"))
    rev = get_task_spec_rev(task if "spec_rev" in task else task.get("context"))
    if raw is None:
        return PathEvidence("plan", (), "missing", spec_rev=rev)
    return PathEvidence("plan", normalize_owned_paths(raw), spec_rev=rev)


def reserved_paths(task: TaskInput, *, now: float | None = None) -> PathEvidence:
    """Only the live claim can report occupancy. Do not infer it from a plan."""
    packet = task.to_dict() if isinstance(task, TaskRecord) else task
    until = packet.get("claim_lease_until")
    context = packet.get("context")
    fence = context.get("delivery_fence") if isinstance(context, Mapping) else None
    retained = isinstance(fence, Mapping) and fence.get("delivery_attempt")
    if not retained and until is not None and (type(until) not in (int, float) or not until > (time() if now is None else now)):
        return PathEvidence("reservation", (), "stale")
    paths = packet.get("reserved_paths")
    if paths is None:
        return PathEvidence("reservation", (), "missing")
    return PathEvidence("reservation", normalize_owned_paths(paths))


def _files(files: Sequence[str]) -> tuple[str, ...]:
    require(isinstance(files, (list, tuple)), "changed paths must be a list")
    paths = tuple(dict.fromkeys(check_safe_relpath(path, "changed path") for path in files))
    require("." not in paths, "a changed file cannot be the repository root")
    return paths


def candidate_paths(
    files: Sequence[str] | None, *, base_sha: str | None = None, commit_sha: str | None = None,
    verified: bool = False, complete: bool = True,
    expected_base: str | None = None, expected_commit: str | None = None,
) -> PathEvidence:
    """Use verified=True only for a trusted diff of the exact specified commits."""
    for name, value in (("base_sha", base_sha), ("commit_sha", commit_sha)):
        if value is not None:
            check_git_sha(value, name)
    if (expected_base is not None and base_sha != expected_base
            or expected_commit is not None and commit_sha != expected_commit):
        return PathEvidence("candidate", (), "stale", base_sha, commit_sha)
    if files is None:
        return PathEvidence("candidate", (), "missing", base_sha, commit_sha)
    attested = verified is True and complete is True and bool(base_sha and commit_sha)
    return PathEvidence("candidate", _files(files), "complete" if complete is True else "partial",
                        base_sha, commit_sha, verified=attested)


def delivered_paths(
    task_or_packet: TaskInput, *, expected_commit: str | None = None, trusted: bool = False,
) -> PathEvidence:
    """Select the settled receipt only. Never substitute the plan or a candidate.

    Historical workers capped their lists at 64 and did not record completeness.
    Even a short historical list is advisory without a positively attested flag.
    Manual completion can supply a summary. Pass trusted=True only after checking
    provenance separately, e.g. against a matching worker settlement.
    """
    packet = task_or_packet.to_dict() if isinstance(task_or_packet, TaskRecord) else task_or_packet
    ctx = packet.get("context") or {}
    summary = ctx.get("completion_summary") if isinstance(ctx, Mapping) else None
    if summary is None:
        summary = packet.get("completion_summary")
    if not isinstance(summary, Mapping):
        return PathEvidence("delivery", (), "missing")
    commit = summary.get("commit_sha")
    base = summary.get("base_sha")
    try:
        if commit is not None:
            check_git_sha(commit, "commit_sha")
        if base is not None:
            check_git_sha(base, "base_sha")
    except ValidationError:
        return PathEvidence("delivery", (), "partial")
    if expected_commit is not None and commit != expected_commit:
        return PathEvidence("delivery", (), "stale", base, commit)
    files = summary.get("changed_files")
    if files is None:
        return PathEvidence("delivery", (), "missing", base, commit)
    try:
        paths = _files(files)
    except ValidationError:
        return PathEvidence("delivery", (), "partial", base, commit)
    complete = summary.get("changed_files_complete") is True
    legacy = "changed_files_complete" not in summary and 0 < len(files) < 64
    return PathEvidence("delivery", paths, "complete" if complete or legacy else "partial",
                        base, commit, verified=trusted is True and complete and commit is not None)
