"""Generic Alembic revision-chain integrity inspection and serialization merge policy."""

from __future__ import annotations

import ast
import os
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.contracts import MergePlan, ReviewVerdict, VerificationResult
from ..core.errors import ConflictError
from ..core.projects import ProjectSpec

DEFAULT_ALEMBIC_MIGRATION_PREFIXES: tuple[str, ...] = ("alembic/versions/",)


@dataclass(frozen=True)
class AlembicChainCheck:
    heads: tuple[str, ...]
    multiple_heads: bool
    broken_links: tuple[str, ...]
    duplicate_revisions: tuple[str, ...] = ()
    has_cycle: bool = False

    @property
    def ok(self) -> bool:
        return (
            len(self.heads) <= 1
            and not self.multiple_heads
            and not self.broken_links
            and not self.duplicate_revisions
            and not self.has_cycle
        )


def parse_alembic_revision_source(source: str) -> tuple[str | None, tuple[str, ...]]:
    """Safely parse `revision` and `down_revision` from an Alembic migration file via AST."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError) as exc:
        raise ConflictError(f"alembic_migration_syntax_error: {exc}") from exc
    revision: str | None = None
    down_revs: list[str] = []
    for node in tree.body:
        target_name: str | None = None
        value_node: ast.AST | None = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target_name = node.targets[0].id
            value_node = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target_name = node.target.id
            value_node = node.value
        if target_name == "revision" and isinstance(value_node, ast.Constant) and isinstance(value_node.value, str):
            revision = value_node.value
        elif target_name == "down_revision" and value_node is not None:
            if isinstance(value_node, ast.Constant) and isinstance(value_node.value, str):
                down_revs.append(value_node.value)
            elif isinstance(value_node, (ast.Tuple, ast.List)):
                for elt in value_node.elts:
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                        down_revs.append(elt.value)
    return revision, tuple(down_revs)


def _has_revision_cycle(revs: dict[str, tuple[str, ...]]) -> bool:
    """Return True if the revision parent graph contains any directed cycle."""
    state: dict[str, int] = {}  # 1 = visiting, 2 = visited
    for start in revs:
        if state.get(start, 0) != 0:
            continue
        stack: list[tuple[str, int]] = [(start, 0)]
        state[start] = 1
        while stack:
            node, idx = stack[-1]
            parents = revs.get(node, ())
            if idx < len(parents):
                stack[-1] = (node, idx + 1)
                nxt = parents[idx]
                if nxt not in revs:
                    continue
                st = state.get(nxt, 0)
                if st == 1:
                    return True
                if st == 0:
                    state[nxt] = 1
                    stack.append((nxt, 0))
            else:
                state[node] = 2
                stack.pop()
    return False


def inspect_alembic_chain_in_git(
    repo_path: Path, commit_sha: str, *, versions_dir: str | tuple[str, ...] = "alembic/versions"
) -> AlembicChainCheck:
    """Inspect the full Alembic revision graph directly from Git objects at `commit_sha`."""
    directories = (versions_dir,) if isinstance(versions_dir, str) else versions_dir
    ls = subprocess.run(
        ["git", "-C", str(repo_path), "ls-tree", "-r", "--name-only", "-z", commit_sha, "--", *directories],
        capture_output=True,
        timeout=30,
        check=False,
    )
    if ls.returncode != 0:
        raise ConflictError(f"cannot inspect migration tree at {commit_sha}: {os.fsdecode(ls.stderr).strip()}")

    revs: dict[str, tuple[str, ...]] = {}
    duplicates: set[str] = set()
    referenced: set[str] = set()
    for raw_path in ls.stdout.split(b"\0"):
        rel_path = os.fsdecode(raw_path)
        if not rel_path.endswith(".py") or rel_path.endswith("__init__.py"):
            continue
        blob = subprocess.run(
            ["git", "-C", str(repo_path), "show", f"{commit_sha}:{rel_path}"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if blob.returncode != 0:
            raise ConflictError(f"cannot inspect migration file {rel_path} at {commit_sha}")
        rev, downs = parse_alembic_revision_source(blob.stdout)
        if rev:
            if rev in revs:
                duplicates.add(rev)
                revs[rev] = tuple(dict.fromkeys((*revs[rev], *downs)))
            else:
                revs[rev] = downs
            referenced.update(downs)

    broken = tuple(sorted(d for d in referenced if d not in revs))
    heads = tuple(sorted(r for r in revs if r not in referenced))
    has_cycle = (bool(revs) and not heads) or _has_revision_cycle(revs)
    return AlembicChainCheck(
        heads=heads,
        multiple_heads=len(heads) > 1,
        broken_links=broken,
        duplicate_revisions=tuple(sorted(duplicates)),
        has_cycle=has_cycle,
    )


def resolve_migration_prefixes(
    config: dict[str, Any],
    *,
    default_prefixes: Sequence[str] = (),
) -> tuple[str, ...]:
    """Resolve effective migration prefixes from `[merge]` then `[verify]`, else `default_prefixes`."""
    merge_cfg = config.get("merge") if isinstance(config.get("merge"), dict) else {}
    verify_cfg = config.get("verify") if isinstance(config.get("verify"), dict) else {}
    if "migration_prefixes" in merge_cfg and merge_cfg["migration_prefixes"] is not None:
        raw: Any = merge_cfg["migration_prefixes"]
    elif "migration_prefixes" in verify_cfg and verify_cfg["migration_prefixes"] is not None:
        raw = verify_cfg["migration_prefixes"]
    else:
        raw = default_prefixes
    if isinstance(raw, str):
        raw = (raw,)
    return tuple(str(p) for p in raw if str(p))


def _touched_prefixes(prefixes: set[str], changed_files: tuple[str, ...]) -> list[str]:
    return sorted(p for p in prefixes if any(path.startswith(p + "/") for path in changed_files))


def _frozen_prefixes(config: dict[str, Any]) -> set[str]:
    merge_cfg = config.get("merge") if isinstance(config.get("merge"), dict) else {}
    raw = merge_cfg.get("frozen_migration_prefixes") or ()
    if isinstance(raw, str):
        raw = (raw,)
    return {str(p).strip().rstrip("/") for p in raw if str(p).strip().rstrip("/")}


def _frozen_rejection(spec: ProjectSpec, changed_files: tuple[str, ...], verified: bool) -> str | None:
    frozen = _frozen_prefixes(spec.config)
    if frozen and not verified:
        return "frozen_migration_diff_unavailable"
    matched = _touched_prefixes(frozen, changed_files)
    if matched:
        return f"frozen_migration_prefix_modified:{','.join(matched)}"
    return None


def _chain_conflict(repo: Path, commit: str, touched: list[str], multichain: bool) -> str | None:
    for prefix in touched:
        chain = inspect_alembic_chain_in_git(repo, commit, versions_dir=prefix)
        if not chain.ok:
            scope = f"{prefix}:" if multichain else ""
            details = [f"heads={len(chain.heads)}", f"broken={len(chain.broken_links)}"]
            if chain.duplicate_revisions:
                details.append(f"duplicates={len(chain.duplicate_revisions)}")
            if chain.has_cycle:
                details.append("cycle=1")
            return f"alembic_chain_conflict:{scope}{','.join(details)}"
    return None


class AlembicMergePolicy:
    """Generic Alembic merge policy supporting single- or multi-chain locks and frozen prefixes."""

    def __init__(
        self,
        default_migration_prefixes: Sequence[str] = (),
        ready_reason: str = "merge_ready",
    ) -> None:
        self.default_migration_prefixes: tuple[str, ...] = tuple(
            str(p) for p in default_migration_prefixes if str(p)
        )
        self.ready_reason = ready_reason

    def _effective_prefixes(self, config: dict[str, Any]) -> tuple[str, ...]:
        merge_cfg = config.get("merge") if isinstance(config.get("merge"), dict) else {}
        fallback = self.default_migration_prefixes
        if not fallback and str(merge_cfg.get("validator") or "").strip().lower() == "alembic":
            fallback = DEFAULT_ALEMBIC_MIGRATION_PREFIXES
        return resolve_migration_prefixes(config, default_prefixes=fallback)

    def resolve_lock_key(
        self,
        spec: ProjectSpec,
        *,
        target_branch: str,
        changed_files: tuple[str, ...],
    ) -> tuple[bool, str]:
        prefixes = {p.strip().rstrip("/") for p in self._effective_prefixes(spec.config) if p.strip().rstrip("/")}
        frozen = _frozen_prefixes(spec.config)
        matched = _touched_prefixes(prefixes | frozen, changed_files)
        if not matched:
            return False, f"branch:{target_branch}"
        key = f"migration-chain:{target_branch}"
        if len(prefixes) > 1 and len(matched) == 1 and matched[0] not in frozen:
            key += f":{matched[0]}"
        return True, key

    def validate_merged_commit(
        self,
        spec: ProjectSpec,
        *,
        merged_commit_sha: str,
        changed_files: tuple[str, ...],
    ) -> None:
        reason = _frozen_rejection(spec, changed_files, verified=True)
        if reason:
            raise ConflictError(reason)
        prefixes = {p.strip().rstrip("/") for p in self._effective_prefixes(spec.config) if p.strip().rstrip("/")}
        touched = _touched_prefixes(prefixes, changed_files)
        if touched:
            verify_cfg = spec.config.get("verify") if isinstance(spec.config.get("verify"), dict) else {}
            repo_path = verify_cfg.get("repo_path")
            if not repo_path:
                raise ConflictError("migration_repo_path_missing")
            reason = _chain_conflict(Path(str(repo_path)), merged_commit_sha, touched, len(prefixes) > 1)
            if reason:
                raise ConflictError(reason)

    def global_trigger_paths(self, spec: ProjectSpec) -> tuple[str, ...]:
        return ("alembic.ini", "alembic", *self._effective_prefixes(spec.config))

    def plan_merge(
        self,
        spec: ProjectSpec,
        *,
        aggregate_key: str,
        head_sha: str,
        changed_files: tuple[str, ...],
        verification: VerificationResult | None,
        review: ReviewVerdict,
        changed_files_verified: bool = True,
        skip_ci_authorized: bool = False,
    ) -> MergePlan:
        mcfg = spec.config.get("merge") if isinstance(spec.config.get("merge"), dict) else {}
        target = str(mcfg.get("target_branch", spec.default_branch))
        strategy = str(mcfg.get("strategy", "squash"))
        prefixes = {p.strip().rstrip("/") for p in self._effective_prefixes(spec.config) if p.strip().rstrip("/")}
        lock_key = f"migration-chain:{target}"
        reason = _frozen_rejection(spec, changed_files, changed_files_verified)
        if reason:
            return MergePlan(
                allowed=False,
                reason=reason,
                strategy=strategy,
                queue_lock_key=lock_key,
                owner_action_required=True,
                target_branch=target,
            )

        if not skip_ci_authorized and (verification is None or verification.status != "passed"):
            return MergePlan(
                allowed=False,
                reason="exact_head_verification_required",
                strategy=strategy,
                target_branch=target,
            )
        if review.status != "approved":
            return MergePlan(
                allowed=False,
                reason=f"review_{review.status}",
                strategy=strategy,
                target_branch=target,
            )
        if not bool(mcfg.get("auto_merge", True)):
            return MergePlan(
                allowed=False,
                reason="manual_merge_configured",
                strategy=strategy,
                target_branch=target,
            )

        touched = _touched_prefixes(prefixes, changed_files)
        if touched:
            multichain = len(prefixes) > 1
            if multichain and len(touched) == 1:
                lock_key += f":{touched[0]}"
            verify_cfg = spec.config.get("verify") if isinstance(spec.config.get("verify"), dict) else {}
            repo_path = verify_cfg.get("repo_path")
            if repo_path and Path(str(repo_path)).is_dir():
                reason = _chain_conflict(Path(str(repo_path)), head_sha, touched, multichain)
                if reason:
                    return MergePlan(
                        allowed=False,
                        reason=reason,
                        strategy=strategy,
                        queue_lock_key=lock_key,
                        requires_rechain=True,
                        target_branch=target,
                    )
            return MergePlan(
                allowed=True,
                reason="migration_fifo_ready",
                strategy=strategy,
                queue_lock_key=lock_key,
                target_branch=target,
            )

        return MergePlan(
            allowed=True,
            reason=self.ready_reason,
            strategy=strategy,
            queue_lock_key=f"branch:{target}",
            target_branch=target,
        )


__all__ = [
    "AlembicChainCheck",
    "AlembicMergePolicy",
    "DEFAULT_ALEMBIC_MIGRATION_PREFIXES",
    "inspect_alembic_chain_in_git",
    "parse_alembic_revision_source",
    "resolve_migration_prefixes",
]
