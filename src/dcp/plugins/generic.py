"""Zero-code declarative plugin (`generic.v1`) supporting globs, parallel lanes & multi-language caches."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any, BinaryIO

from ..core.review_policy import BLOCKING_SEVERITIES, review_cfg, review_post_land_cfg, review_severity
from ..core.contracts import (
    MergePlan,
    ReviewFinding,
    ReviewVerdict,
    RunSpec,
    VerificationResult,
    WakeSignal,
)
from ..core.errors import ValidationError
from ..core.verify_policy import require_selected_commands, select_commands, validate_verify, verify_executor, verify_strategy
from ..core.projects import ProjectSpec
from .alembic_migration import AlembicMergePolicy, resolve_migration_prefixes
from .protocol import AcceptanceVerifier, ProjectPlugin, resolve_review_mode
from .python_monorepo import PythonMonorepoVerifyProvider, inspect_python_wiring_in_git
from .strict_review import StrictSingleGenReviewGate


def _resolve_serialized_path_lock_key(
    merge_cfg: dict[str, Any],
    target_branch: str,
    changed_files: tuple[str, ...],
) -> tuple[bool, str]:
    raw = merge_cfg.get("serialized_path_prefixes") or ()
    if isinstance(raw, str):
        raw = (raw,)
    prefixes = sorted({str(p).strip().rstrip("/") for p in raw if str(p).strip().rstrip("/")})
    if not prefixes:
        return False, f"branch:{target_branch}"
    matched = [
        p for p in prefixes if any(path == p or path.startswith(p + "/") for path in changed_files)
    ]
    if not matched:
        return False, f"branch:{target_branch}"
    if len(matched) == 1 and not any(ch.isspace() for ch in matched[0]):
        return True, f"resource-lock:{target_branch}:{matched[0]}"
    return True, f"resource-lock:{target_branch}"


class DeclarativeVerifyProvider:
    def __init__(self) -> None:
        self._monorepo = PythonMonorepoVerifyProvider()

    def global_trigger_paths(self, spec: ProjectSpec) -> tuple[str, ...]:
        vcfg = spec.config.get("verify", {})
        if isinstance(vcfg, dict) and verify_strategy(vcfg) == "python_monorepo":
            return self._monorepo.global_trigger_paths(spec)
        return ()

    def build_run_spec(
        self,
        spec: ProjectSpec,
        *,
        aggregate_key: str,
        commit_sha: str,
        changed_files: tuple[str, ...],
        source_repo_path: str | None = None,
        mode: str = "targeted",
    ) -> RunSpec:
        if mode not in ("targeted", "full"):
            raise ValidationError(f"unsupported verify mode: {mode}")
        vcfg = spec.config.get("verify", {})
        validate_verify(vcfg, generic=True)
        strategy = verify_strategy(vcfg)
        if strategy == "python_monorepo":
            return self._monorepo.build_run_spec(
                spec,
                aggregate_key=aggregate_key,
                commit_sha=commit_sha,
                changed_files=changed_files,
                source_repo_path=source_repo_path,
                mode=mode,
            )
        executor = verify_executor(vcfg)
        commands = select_commands(vcfg, changed_files, mode)
        require_selected_commands(commands, vcfg, executor=executor, changed_files=changed_files, mode=mode)
        reasons = [f"mode:{mode}", *(f"selected:{c.name}" for c in commands)]

        repo_path = source_repo_path or vcfg.get("repo_path")
        return RunSpec(
            project_id=spec.project_id,
            aggregate_key=aggregate_key,
            commit_sha=commit_sha,
            executor=executor,
            commands=tuple(commands),
            source_repo_path=str(repo_path) if repo_path else None,
            shared_cache_key=vcfg.get("shared_cache_key", vcfg.get("env_template")),
            docker_image=vcfg.get("docker_image"),
            fail_fast=bool(vcfg.get("fail_fast", False)),
            reasons=tuple(reasons),
        )


class DeclarativeReviewGate:
    def __init__(self) -> None:
        self._strict = StrictSingleGenReviewGate()

    def evaluate(
        self,
        spec: ProjectSpec,
        *,
        aggregate_key: str,
        head_sha: str,
        review_input: dict[str, Any],
        now: float,
    ) -> ReviewVerdict:
        rcfg = review_cfg(spec.config)
        mode = resolve_review_mode(spec, self)
        if mode in ("strict", "strict_single_gen"):
            return self._strict.evaluate(
                spec,
                aggregate_key=aggregate_key,
                head_sha=head_sha,
                review_input=review_input,
                now=now,
            )
        if mode == "none":
            return ReviewVerdict(status="approved", reason="review_not_required")

        if review_input.get("observation_incomplete"):
            return ReviewVerdict(status="uncertain", reason="review_observation_incomplete")
        findings = tuple(
            ReviewFinding(
                finding_id=str(f.get("id", i)),
                severity=str(f.get("severity", "unknown")),
                resolved=bool(f.get("resolved", False)),
                summary=str(f.get("summary", "")),
                path=f.get("path"),
            )
            for i, f in enumerate(review_input.get("findings", []))
        )
        blocking = rcfg.get("blocking_severities", BLOCKING_SEVERITIES)
        unresolved = [f for f in findings if not f.resolved and review_severity(f.severity) in blocking]
        if unresolved:
            counts: dict[str, int] = {}
            for f in unresolved:
                counts[f.severity] = counts.get(f.severity, 0) + 1
            return ReviewVerdict(
                status="blocked",
                reason="unresolved_review_findings",
                generation_count=int(review_input.get("generation_count", 1)),
                unresolved_counts=counts,
                findings=tuple(unresolved),
            )

        if mode == "optional":
            return ReviewVerdict(status="approved", reason="optional_review_clear")

        if mode == "github_approval":
            approvals = int(review_input.get("approvals", 0))
            required = int(rcfg.get("min_approvals", 1))
            if approvals >= required:
                return ReviewVerdict(status="approved", reason="approvals_satisfied")
            return ReviewVerdict(status="waiting", reason=f"awaiting_approvals:{approvals}/{required}")

        return ReviewVerdict(status="uncertain", reason=f"unknown_review_mode:{mode}")


def _wiring_repo(spec: ProjectSpec) -> Path | None:
    repo_path = (spec.config.get("verify") or {}).get("repo_path")
    if repo_path and Path(repo_path).is_dir():
        return Path(repo_path)
    return None


def _wiring_summary(result: dict[str, Any]) -> str:
    if result["ok"]:
        return f"PASS ({result['checked_new_modules']} new modules checked)"
    findings = {key: result[key] for key in ("orphan_modules", "hollow_kwargs") if result[key]}
    return "FAIL " + json.dumps(findings, ensure_ascii=False)


def _merge_wiring_guard(spec):
    merge_cfg = spec.config.get("merge")
    guard = merge_cfg.get("wiring_guard") if isinstance(merge_cfg, dict) else None
    enabled = bool(isinstance(guard, dict) and guard.get("enabled", False))
    if guard is None:
        acc_guard = review_post_land_cfg(spec.config).get("wiring_guard")
        if isinstance(acc_guard, dict) and acc_guard.get("enabled", True) and acc_guard.get("enforce_on_merge", False):
            guard = acc_guard
            enabled = True
    return guard if enabled else None


def enforce_merge_wiring_guard(
    spec: ProjectSpec,
    *,
    merged_commit_sha: str,
    changed_files: tuple[str, ...],
    base_sha: str | None = None,
) -> None:
    guard = _merge_wiring_guard(spec)
    if guard:
        repo = _wiring_repo(spec)
        if repo is None:
            return
        result = inspect_python_wiring_in_git(repo, merged_commit_sha, changed_files, guard, base_sha=base_sha)
        if not result["ok"]:
            raise ValidationError(f"Python wiring guard: {_wiring_summary(result)}")


class DeclarativeAcceptanceVerifier(AcceptanceVerifier):
    def preview_wiring(self, spec, *, base_sha, head_sha, changed_files, projected):
        """Use the merge policy against a readable candidate or a projected Git tree."""
        guard = _merge_wiring_guard(spec)
        if not guard or not any(p.endswith(".py") for p in changed_files):
            return None
        repo = _wiring_repo(spec)
        identity = {"base": base_sha, "head": head_sha, "basis": "projected_tree" if projected else "candidate"}
        unavailable = {**identity, "status": "unavailable"}
        if not repo:
            return unavailable
        # A preview can name local-only objects. Do not substitute the target or
        # fetch a missing object. The worker already resolved its exact tree.
        try:
            if not projected:
                for ref in (head_sha, base_sha):
                    obj = subprocess.run(
                        ["git", "-C", str(repo), "cat-file", "-t", ref], capture_output=True,
                        timeout=10, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
                    )
                    if obj.returncode or obj.stdout.strip() != b"commit":
                        return unavailable
            result = inspect_python_wiring_in_git(repo, head_sha, changed_files, guard, base_sha=base_sha)
        except (OSError, subprocess.SubprocessError, ValidationError):
            # An inconclusive inspection never becomes an authoritative pass.
            # The existing merge-time validator remains mandatory.
            return unavailable
        return {**identity, "status": "passed" if result["ok"] else "failed",
                "checked_new_modules": result["checked_new_modules"],
                **{key: result[key][:10] for key in ("orphan_modules", "hollow_kwargs") if result[key]},
                "finding_count": len(result["orphan_modules"]) + len(result["hollow_kwargs"])}

    def requires_human_signoff(self, spec: ProjectSpec, task_id: str, goal_item_ids: tuple[str, ...]) -> bool:
        cfg = review_post_land_cfg(spec.config)
        signoff_set = {str(x).strip() for x in (cfg.get("human_signoff_items") or ()) if str(x).strip()}
        return bool(set(goal_item_ids) & signoff_set)

    def build_mechanical_checks(
        self,
        spec: ProjectSpec,
        *,
        task_ids: tuple[str, ...],
        head_sha: str,
        base_sha: str | None = None,
        changed_files: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        cfg = review_post_land_cfg(spec.config)
        checks = [dict(item) for item in (cfg.get("mechanical_checks") or ())]
        guard = cfg.get("wiring_guard")
        if not (isinstance(guard, dict) and guard.get("enabled", True) and head_sha):
            return checks
        repo = _wiring_repo(spec)
        if repo is None:
            return checks
        commit = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", "--end-of-options", f"{head_sha}^{{commit}}"],
            capture_output=True,
        )
        if commit.returncode == 0:
            effective_base = base_sha
            if effective_base:
                base_chk = subprocess.run(
                    ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", "--end-of-options", f"{effective_base}^{{commit}}"],
                    capture_output=True,
                )
                if base_chk.returncode != 0:
                    effective_base = None
            result = inspect_python_wiring_in_git(repo, head_sha, changed_files, guard, base_sha=effective_base)
            checks.append({"name": "python-wiring-probe", "summary": _wiring_summary(result)})
        return checks


class DeclarativeMergePolicy:
    def __init__(self) -> None:
        self._alembic = AlembicMergePolicy(default_migration_prefixes=(), ready_reason="ready_to_merge")

    @staticmethod
    def _uses_alembic(spec: ProjectSpec) -> bool:
        mcfg = spec.config.get("merge") if isinstance(spec.config.get("merge"), dict) else {}
        if str(mcfg.get("validator") or "").strip().lower() == "alembic":
            return True
        if resolve_migration_prefixes(spec.config, default_prefixes=()):
            return True
        frozen = mcfg.get("frozen_migration_prefixes") or ()
        if isinstance(frozen, str):
            frozen = (frozen,)
        return any(str(p).strip().rstrip("/") for p in frozen)

    def global_trigger_paths(self, spec: ProjectSpec) -> tuple[str, ...]:
        return self._alembic.global_trigger_paths(spec) if self._uses_alembic(spec) else ()

    def resolve_lock_key(
        self,
        spec: ProjectSpec,
        *,
        target_branch: str,
        changed_files: tuple[str, ...],
    ) -> tuple[bool, str]:
        if self._uses_alembic(spec):
            is_mig, lock_key = self._alembic.resolve_lock_key(
                spec,
                target_branch=target_branch,
                changed_files=changed_files,
            )
            if is_mig:
                return True, lock_key
        mcfg = spec.config.get("merge") if isinstance(spec.config.get("merge"), dict) else {}
        return _resolve_serialized_path_lock_key(mcfg, target_branch, changed_files)

    def requires_candidate_validation(self, spec: ProjectSpec) -> bool:
        if getattr(self.validate_merged_commit, "__func__", None) is not DeclarativeMergePolicy.validate_merged_commit:
            return True
        return self._uses_alembic(spec) or bool(_merge_wiring_guard(spec))

    def validate_merged_commit(
        self,
        spec: ProjectSpec,
        *,
        merged_commit_sha: str,
        changed_files: tuple[str, ...],
        base_sha: str | None = None,
    ) -> None:
        if self._uses_alembic(spec):
            self._alembic.validate_merged_commit(
                spec,
                merged_commit_sha=merged_commit_sha,
                changed_files=changed_files,
            )
        enforce_merge_wiring_guard(
            spec,
            merged_commit_sha=merged_commit_sha,
            changed_files=changed_files,
            base_sha=base_sha,
        )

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
        strategy = str(mcfg.get("strategy", "squash"))
        target = str(mcfg.get("target_branch", spec.default_branch))
        if self._uses_alembic(spec):
            plan = self._alembic.plan_merge(
                spec,
                aggregate_key=aggregate_key,
                head_sha=head_sha,
                changed_files=changed_files,
                verification=verification,
                review=review,
                changed_files_verified=changed_files_verified,
                skip_ci_authorized=skip_ci_authorized,
            )
            if not plan.allowed or (plan.queue_lock_key and plan.queue_lock_key != f"branch:{target}"):
                return plan
            is_res, res_key = _resolve_serialized_path_lock_key(mcfg, target, changed_files)
            if is_res:
                return MergePlan(
                    allowed=plan.allowed,
                    reason=plan.reason,
                    strategy=plan.strategy,
                    queue_lock_key=res_key,
                    requires_rechain=plan.requires_rechain,
                    target_branch=plan.target_branch,
                    owner_action_required=plan.owner_action_required,
                )
            return plan

        if not skip_ci_authorized and (verification is None or verification.status != "passed"):
            return MergePlan(allowed=False, reason="verification_not_passed", strategy=strategy, target_branch=target)
        if review.status != "approved":
            return MergePlan(allowed=False, reason=f"review_{review.status}", strategy=strategy, target_branch=target)
        if not bool(mcfg.get("auto_merge", True)):
            return MergePlan(allowed=False, reason="manual_merge_configured", strategy=strategy, target_branch=target)
        _, lock_key = _resolve_serialized_path_lock_key(mcfg, target, changed_files)
        return MergePlan(
            allowed=True,
            reason="ready_to_merge",
            strategy=strategy,
            queue_lock_key=lock_key,
            target_branch=target,
        )


class FileInboxWakeNotifier:
    """Delivers structured wake signals into an flock-protected JSONL inbox."""

    idempotent_by_delivery_id: bool = True

    path_key = "inbox_path"

    @staticmethod
    def build_record(signal: WakeSignal) -> dict[str, Any]:
        return {**signal.to_dict(), "delivered_at": time.time()}

    def _inbox_path(self, spec: ProjectSpec) -> Path | None:
        path = spec.config.get("wake", {}).get(self.path_key)
        return Path(str(path)).expanduser().resolve() if path else None

    @staticmethod
    def _contains(fh: BinaryIO, delivery_id: str) -> bool:
        fh.seek(0)
        for line in fh:
            try:
                entry = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if isinstance(entry, dict) and entry.get("delivery_id") == delivery_id:
                return True
        return False

    def verify_delivery(self, spec: ProjectSpec, delivery_id: str) -> bool | None:
        path = self._inbox_path(spec)
        if path is None:
            return None  # An earlier write cannot be checked without its destination.
        try:
            fh = path.open("rb")
        except FileNotFoundError:
            return False
        with fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_SH)
            if not self._contains(fh, delivery_id):
                return False
            # An append may have reached the kernel just before the writer died in fsync.
            os.fsync(fh.fileno())
            return True

    def deliver(self, spec: ProjectSpec, signal: WakeSignal) -> dict[str, Any]:
        path = self._inbox_path(spec)
        if path is None:
            return {"status": "unconfigured", "delivery_id": signal.delivery_id}
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(self.build_record(signal), sort_keys=True) + "\n"
        with path.open("a+b") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            duplicate = self._contains(fh, signal.delivery_id)
            if not duplicate:
                # Keep the next record parseable after an interrupted append.
                if fh.seek(0, os.SEEK_END):
                    fh.seek(-1, os.SEEK_END)
                    if fh.read(1) != b"\n":
                        fh.write(b"\n")
                fh.write(line.encode("utf-8"))
                fh.flush()
            os.fsync(fh.fileno())
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return {"delivered_to": str(path), "delivery_id": signal.delivery_id, "deduplicated": duplicate}


def build_generic_plugin() -> ProjectPlugin:
    return ProjectPlugin(
        name="generic.v1",
        verify=DeclarativeVerifyProvider(),
        review=DeclarativeReviewGate(),
        merge=DeclarativeMergePolicy(),
        wake=FileInboxWakeNotifier(),
        acceptance=DeclarativeAcceptanceVerifier(),
    )
