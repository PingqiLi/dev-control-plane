"""Five clean plugin extension slots for project-pluggable control plane behavior.

Extension slots:
1. `VerifyProvider` — verification lane/command selection
2. `ReviewGate` — review readiness evaluation
3. `MergePolicy` — merge planning, serialization lock resolution, and post-merge validation
4. `WakeNotifier` — owner wake/closeout signal delivery
5. `AcceptanceVerifier` (optional) — batch independent acceptance probe & signoff policy

Core depends ONLY on these protocols and never imports any concrete project plugin.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import inspect
from typing import Any, Protocol

from ..core.errors import NotFoundError, ValidationError
from ..core.projects import ProjectSpec
from ..core.review_policy import review_cfg
from ..core.contracts import MergePlan, ReviewVerdict, RunSpec, VerificationResult, WakeSignal


class VerifyProvider(Protocol):
    """Selects what checks to run and which executor to use for a commit."""

    def build_run_spec(
        self,
        spec: ProjectSpec,
        *,
        aggregate_key: str,
        commit_sha: str,
        changed_files: tuple[str, ...],
        source_repo_path: str | None = None,
        mode: str = "targeted",
    ) -> RunSpec: ...


class ReviewGate(Protocol):
    """Evaluates review readiness from collected review inputs."""

    def evaluate(
        self,
        spec: ProjectSpec,
        *,
        aggregate_key: str,
        head_sha: str,
        review_input: dict[str, Any],
        now: float,
    ) -> ReviewVerdict: ...


class MergePolicy(Protocol):
    """Decides merge eligibility, strategy, serialization lock keys, and post-merge validation."""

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
    ) -> MergePlan: ...

    def resolve_lock_key(
        self,
        spec: ProjectSpec,
        *,
        target_branch: str,
        changed_files: tuple[str, ...],
    ) -> tuple[bool, str]: ...

    def validate_merged_commit(
        self,
        spec: ProjectSpec,
        *,
        merged_commit_sha: str,
        changed_files: tuple[str, ...],
    ) -> None: ...


def resolve_review_mode(spec: ProjectSpec, gate: Any) -> str:
    """Resolve effective review mode using the gate's default when `review.mode` is unset."""
    default = str(getattr(gate, "default_review_mode", "optional"))
    return str(review_cfg(spec.config).get("mode", default)).strip().lower()


def gate_requires_live_review(spec: ProjectSpec, gate: Any) -> bool:
    """Return True when strict review config or the gate itself requires live review observations."""
    if resolve_review_mode(spec, gate) in ("strict", "strict_single_gen", "github_approval"):
        return True
    checker = getattr(gate, "requires_live_review", None)
    return bool(checker(spec)) if callable(checker) else False


def collect_plugin_global_triggers(plugin: Any, spec: ProjectSpec) -> tuple[str, ...]:
    """Collect plugin-declared global trigger paths that invalidate disjoint merge reuse."""
    triggers: list[str] = []
    for slot in ("verify", "merge"):
        part = getattr(plugin, slot, None)
        getter = getattr(part, "global_trigger_paths", None)
        if callable(getter):
            for item in getter(spec) or ():
                text = str(item).strip()
                if text:
                    triggers.append(text)
    return tuple(dict.fromkeys(triggers))


def resolve_merge_lock_key(
    policy: Any,
    spec: ProjectSpec,
    *,
    target_branch: str,
    changed_files: Sequence[str],
) -> tuple[bool, str]:
    """Resolve `(requires_serial_lock, lock_key)` with safe fallback for legacy MergePolicy plugins."""
    resolver = getattr(policy, "resolve_lock_key", None)
    if callable(resolver):
        serialized, lock_key = resolver(
            spec,
            target_branch=target_branch,
            changed_files=tuple(changed_files),
        )
        return bool(serialized), str(lock_key)
    return False, f"branch:{target_branch}"


def requires_candidate_validation(policy: Any, spec: ProjectSpec) -> bool:
    """Validators require an inspectable candidate unless they explicitly opt out."""
    required = getattr(policy, "requires_candidate_validation", None)
    if callable(required):
        return required(spec)
    return callable(getattr(policy, "validate_merged_commit", None))


def validate_post_merge(
    policy: Any,
    spec: ProjectSpec,
    *,
    merged_commit_sha: str,
    changed_files: Sequence[str],
    base_sha: str | None = None,
) -> None:
    """Invoke `MergePolicy.validate_merged_commit` with no-op fallback for legacy plugins."""
    validator = getattr(policy, "validate_merged_commit", None)
    if callable(validator):
        kwargs: dict[str, Any] = {
            "merged_commit_sha": merged_commit_sha,
            "changed_files": tuple(changed_files),
        }
        if base_sha is not None:
            try:
                params = inspect.signature(validator).parameters
            except (TypeError, ValueError):
                params = {}
            if "base_sha" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
                kwargs["base_sha"] = base_sha
        validator(spec, **kwargs)


class WakeNotifier(Protocol):
    """Delivers an actionable wake/closeout signal back to the original owner."""

    def deliver(self, spec: ProjectSpec, signal: WakeSignal) -> dict[str, Any]: ...


class AcceptanceVerifier(Protocol):
    """Optional project-pluggable acceptance probe builder for batch independent review."""

    def build_mechanical_checks(
        self,
        spec: ProjectSpec,
        *,
        task_ids: tuple[str, ...],
        head_sha: str,
    ) -> list[dict[str, Any]]: ...

    def requires_human_signoff(self, spec: ProjectSpec, task_id: str, goal_item_ids: tuple[str, ...]) -> bool: ...


@dataclass(frozen=True)
class ProjectPlugin:
    """Bundled adapter implementing project hooks for a project class."""

    name: str
    verify: VerifyProvider
    review: ReviewGate
    merge: MergePolicy
    wake: WakeNotifier
    acceptance: AcceptanceVerifier | None = None


def preview_wiring(plugin, spec, *, base_sha, head_sha, changed_files, projected=False):
    """Optional, read-only early feedback. Older adapters keep their final checks."""
    check = getattr(plugin.acceptance, "preview_wiring", None)
    if not callable(check) or not base_sha or not head_sha or not changed_files:
        return None
    return check(spec, base_sha=base_sha, head_sha=head_sha, changed_files=changed_files,
                 projected=projected)


class PluginRegistry:
    """Explicit registry mapping adapter names (e.g. 'generic.v1') to ProjectPlugin."""

    def __init__(self) -> None:
        self._plugins: dict[str, ProjectPlugin] = {}

    def register(self, plugin: ProjectPlugin) -> None:
        if not plugin.name:
            raise ValidationError("plugin name must be non-empty")
        if plugin.name in self._plugins:
            raise ValidationError(f"duplicate project plugin: {plugin.name}")
        self._plugins[plugin.name] = plugin

    def get(self, name: str) -> ProjectPlugin:
        plugin = self._plugins.get(name)
        if plugin is None:
            raise NotFoundError(f"project plugin not registered: {name}. Install the adapter that provides this dcp.plugins entry point.")
        return plugin

    def list_names(self) -> list[str]:
        return sorted(self._plugins.keys())
