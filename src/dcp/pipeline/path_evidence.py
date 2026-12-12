"""Resolve advisory task entry points against an immutable repository tree."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import subprocess

from ..core.errors import ConflictError, ValidationError
from ..core.projects import ProjectSpec
from ..core.schema import check_branch_name, check_git_sha
from ..core.tasks.models import TaskRecord
from ..core.tasks.path_inputs import PathEvidence, planned_paths
from ..core.tasks.verification_plan import hard_path_references


_MAX_REFERENCES = 64


def _git(repo: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(repo), "--literal-pathspecs", *args], capture_output=True,
        check=True, timeout=5,
    ).stdout


@lru_cache(maxsize=256)
def _tracked_files(repo: Path, commit: str, references: tuple[str, ...]) -> tuple[str, ...]:
    # Only exact names, no recursive directory walks, globs, working files or symlinks.
    tree = _git(repo, "ls-tree", "--full-tree", "-z", commit, "--", *references)
    found = set()
    for row in tree.split(b"\0"):
        meta, _, path = row.partition(b"\t")
        if meta.startswith((b"100644 blob ", b"100755 blob ")):
            found.add(path.decode("utf-8"))
    return tuple(p for p in references if p in found)


def opening_paths(
    spec: ProjectSpec, task: TaskRecord, *, repo_dir: str | Path | None = None, base_sha: str | None = None,
) -> PathEvidence:
    """Select bounded suggestions, never authorization, CI proof or a live lease.

    Explicit files remain useful even when the file is yet to be created.
    Prefer a confirmed entry point over its broad planned ancestor for matching.
    A caller already holding a pinned baseline may pass it directly.
    """
    plan = planned_paths(task)
    commands = (spec.config.get("verify") or {}).get("commands") or ()
    names = {cmd["name"] for cmd in commands if isinstance(cmd, dict) and isinstance(cmd.get("name"), str)}
    references = hard_path_references(task.acceptance, names, limit=_MAX_REFERENCES + 1)
    if base_sha is not None:
        check_git_sha(base_sha, "base_sha")
    if not references:
        return PathEvidence("opening", plan.paths, base_sha=base_sha, spec_rev=plan.spec_rev)
    repo = repo_dir or (spec.config.get("verify") or {}).get("repo_path") or (
        spec.config.get("goal_catalog") or {}).get("repo_path")
    if not repo:
        return PathEvidence("opening", plan.paths, "partial", base_sha, spec_rev=plan.spec_rev)
    try:
        root = Path(repo).resolve()
        if base_sha is None:
            target = (spec.config.get("merge") or {}).get("target_branch", spec.default_branch)
            ref = f"refs/heads/{check_branch_name(target)}^{{commit}}"
            base_sha = check_git_sha(_git(root, "rev-parse", "--verify", ref).decode().strip(), "base_sha")
        entries = _tracked_files(root, base_sha, references[:_MAX_REFERENCES])
    except (OSError, subprocess.SubprocessError, UnicodeError, ValidationError):
        return PathEvidence("opening", plan.paths, "partial", base_sha, spec_rev=plan.spec_rev)

    remaining = (p for p in plan.paths if not any(p == "." or e.startswith(p + "/") for e in entries))
    status = "partial" if len(references) > _MAX_REFERENCES else "complete"
    return PathEvidence("opening", tuple(dict.fromkeys((*entries, *remaining))), status, base_sha,
                        spec_rev=plan.spec_rev, entrypoints=entries)


def git_delivery_paths(repo: str | Path, *, base_sha: str, commit_sha: str) -> PathEvidence:
    """Rebuild full evidence from a known target update, even for a multi-commit FF.

    The caller supplies the actual old and new refs from the settlement. Guessing
    the first parent of the final commit would omit earlier fast-forward commits.
    """
    from .merge import task_delivery_paths

    check_git_sha(base_sha, "base_sha")
    check_git_sha(commit_sha, "commit_sha")
    root = Path(repo)
    try:
        paths = task_delivery_paths(root, base_sha, commit_sha)
    except ConflictError:
        # The land helper rejects empty changes. In a read-only replay, preserve
        # a proven empty change but do not suppress other merge errors.
        trees = _git(root, "rev-parse", f"{base_sha}^{{tree}}", f"{commit_sha}^{{tree}}").splitlines()
        if len(trees) != 2 or trees[0] != trees[1]:
            raise
        paths = ()
    return PathEvidence("delivery", paths, "complete", base_sha, commit_sha, verified=True)
