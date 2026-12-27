"""Unified verification orchestrator with Git tree-SHA lane caching & complete CAS pinning.

Fixes all v2 adversarial findings:
- Stores full skeleton in `verification_runs` at start AND reads core columns directly in
  `_read_result()`, eliminating `KeyError: 'run_id'` HTTP 500 on running/crashed runs.
- Registers ALL CAS digests (evidence + every step stdout/stderr) in `cas_pins` so GC can
  never dangle step logs.
- Supports lane-level incremental reuse via `lane_cache` keyed by
  `(project_id, lane_name, git_tree_sha(input_paths), env_key, cmd_digest)`.
- Supports `cancel_event` propagation to executors.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Mapping

from ..core.cache import ImmutableCache
from ..core.contracts import CheckCommand, RunSpec, StepResult, VerificationResult
from ..core.db import LANE_CACHE_TTL_SECONDS, StateDB
from ..core.errors import ConflictError, ValidationError
from ..core.projects import ProjectSpec
from ..core.schema import canonical_text, loads_strict_json, sha256_json
from ..core.test_failures import (
    active_failure_boost, ingest_verification_result, load_open_failure_files, load_step_event_payloads,
)
from ..core.test_timings import active_file_timings, active_lane_history, load_file_timings
from ..executors import DockerHostExecutor, GitHubActionsExecutor, LocalSandboxExecutor, WorkspaceManager
from ..plugins.protocol import ProjectPlugin
from .checkpoint_resume import (
    finalize_resumed_result,
    plan_checkpoint_resume,
    settle_interrupted_runs,
    settle_maintenance_interrupted_run,
)
from .targeted_rerun import apply_targeted_nodeids_to_run_spec
from .verification_reuse import (
    build_lane_callback, ci_rows, clean_interruption, previous_targeted_lanes, record_lane, resolve_preverified_steps,
)
from .verification_summary import pack_summary, unpack_summary
from .verify_dispatch import dispatch_run_spec

_LOG = logging.getLogger(__name__)


def _precheck_commands(commands: tuple[CheckCommand, ...], *, fallback=True) -> tuple[CheckCommand, ...]:
    def heavy(cmd: CheckCommand) -> bool:
        invocation = " ".join((cmd.name, *cmd.argv)).lower()
        if cmd.effective_services() or re.search(r"(?<![a-z])(integration|e2e|full|benchmark)(?![a-z])", invocation):
            return True
        # Bare pytest and broad directory targets run a suite. A file, node id
        # or explicit test selector lets the provider bound the work.
        for index, arg in enumerate(cmd.argv):
            if Path(arg).name in ("pytest", "py.test"):
                return not any(
                    target.endswith(".py") or "::" in target or target.startswith("-k") or target == "-m"
                    for target in cmd.argv[index + 1:]
                )
        return False

    light = tuple(cmd for cmd in commands if not heavy(cmd))
    stage_zero = tuple(cmd for cmd in light if cmd.stage == 0)
    if stage_zero or not commands or not fallback:
        return stage_zero
    return (min(light or commands, key=lambda cmd: (cmd.timeout_seconds, cmd.stage)),)


@dataclass(frozen=True)
class _ReviewPrefix:
    """In-process only. Never deserialize a continuation from an operation or a client."""

    plan_digest: str
    base: str
    commands: tuple[CheckCommand, ...]
    result: VerificationResult

    def completed(self, plan, base):
        result = self.result
        if (self.base != base or plan.plan_digest != self.plan_digest or result.status != "passed"
                or result.project_id != plan.project_id or result.aggregate_key != plan.aggregate_key
                or result.commit_sha != plan.commit_sha or result.executor != plan.executor
                or len(result.steps) != len(self.commands)):
            return {}
        steps = {}
        for cmd, step in zip(self.commands, result.steps):
            if cmd not in plan.commands or not step.passed or step.name != cmd.name or step.argv != cmd.argv:
                return {}
            steps[step.name] = replace(step, reused_from_run_id=result.run_id, reuse_reason="before_review")
        return steps


@dataclass(frozen=True)
class PreparedExternalResult:
    result: VerificationResult
    outcome: str
    owner_id: str
    timestamp: float
    summary_json: str
    publication_digests: tuple[str, ...] = ()
    step_payloads: dict[str, dict[str, Any]] | None = None
    task_id: str | None = None
    operation_id: str | None = None
    base_sha: str | None = None
    integration_tree_sha: str | None = None
    docker_image: str | None = None


class _InflightRun:
    """In-process singleflight latch deduplicating concurrent identical verification requests."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: VerificationResult | None = None


class VerificationService:
    def __init__(
        self,
        db: StateDB,
        workspaces: WorkspaceManager,
        *,
        cache: ImmutableCache | None = None,
        local_executor: LocalSandboxExecutor | None = None,
        docker_executor: DockerHostExecutor | None = None,
        github_executor: GitHubActionsExecutor | None = None,
        capacity_gate=None,
        stale_running_seconds: float = 3600.0,
        maintenance_requeue: Callable[[], bool] | None = None,
    ) -> None:
        self._maintenance_requeue = maintenance_requeue
        self.capacity_gate = capacity_gate
        self.db = db
        self.workspaces = workspaces
        self.cache = cache or ImmutableCache(db.cas)
        self.local_executor = local_executor or LocalSandboxExecutor(workspaces, db.cas)
        self.docker_executor = docker_executor or DockerHostExecutor(workspaces, db.cas)
        self.github_executor = github_executor or GitHubActionsExecutor(db.cas, self.cache)
        self._stale_running_seconds = max(0.0, float(stale_running_seconds))
        self._inflight_lock = threading.Lock()
        self._inflight: dict[tuple[str, str, str], _InflightRun] = {}

    @staticmethod
    def _repository_identity(spec: ProjectSpec) -> str:
        return f"{spec.provider}:{spec.host}:{spec.repository_id}:{spec.repository_slug}"

    def resolve_run_spec(self, spec: ProjectSpec, run_spec: RunSpec) -> RunSpec:
        """Resolve full execution plan (repo identity, required workflows, effective image/cache) BEFORE hashing."""
        vcfg = spec.config.get("verify", {}) if isinstance(spec.config, dict) else {}
        repo_identity = run_spec.repository_identity or self._repository_identity(spec)
        if run_spec.executor == "github_actions":
            raw_wfs = run_spec.required_workflows or tuple(vcfg.get("required_workflows", ()))
            required_workflows = tuple(str(w).strip() for w in raw_wfs if str(w).strip())
        else:
            required_workflows = tuple(str(w).strip() for w in run_spec.required_workflows if str(w).strip())

        docker_image = run_spec.docker_image
        if docker_image is None and run_spec.executor == "docker_host":
            cfg_img = vcfg.get("docker_image")
            docker_image = str(cfg_img) if cfg_img else getattr(self.docker_executor, "default_image", None)

        shared_cache_key = run_spec.shared_cache_key
        if shared_cache_key is None:
            cfg_cache = vcfg.get("shared_cache_key", vcfg.get("env_template"))
            shared_cache_key = str(cfg_cache) if cfg_cache is not None else None

        return replace(
            run_spec,
            repository_identity=repo_identity,
            required_workflows=required_workflows,
            docker_image=docker_image,
            shared_cache_key=shared_cache_key,
        )

    def build_run_spec(
        self,
        spec: ProjectSpec,
        plugin: ProjectPlugin,
        *,
        aggregate_key: str,
        commit_sha: str,
        changed_files: tuple[str, ...] = (),
        source_repo_path: str | None = None,
        mode: str = "targeted",
        targeted_nodeids: tuple[str, ...] = (),
        targeted_lane: str | None = None,
    ) -> RunSpec:
        """Build and fully resolve the canonical `RunSpec` for a project (shared by worker & Pull Runner)."""
        is_targeted_rerun = bool(targeted_nodeids) or mode == "targeted_rerun"
        if is_targeted_rerun and not targeted_nodeids:
            raise ValidationError("targeted_rerun mode requires non-empty targeted_nodeids")
        plugin_mode = "full" if is_targeted_rerun else ("targeted" if mode == "precheck" else mode)
        with self.db.read() as conn:
            timings = {
                family: load_file_timings(conn, spec.project_id, lane_family=family, exclude_commit_sha=commit_sha)
                for family in ("fast", "integration")
            }
            boost = load_open_failure_files(conn, spec.project_id)
        history = previous_targeted_lanes(self.db, spec.project_id, aggregate_key) if plugin_mode == "targeted" else ()
        history_token = active_lane_history.set(history)
        timing_token = active_file_timings.set(timings)
        boost_token = active_failure_boost.set(boost)
        try:
            raw_spec = plugin.verify.build_run_spec(
                spec,
                aggregate_key=aggregate_key,
                commit_sha=commit_sha,
                changed_files=changed_files,
                source_repo_path=source_repo_path,
                mode=plugin_mode,
            )
        finally:
            active_failure_boost.reset(boost_token)
            active_file_timings.reset(timing_token)
            active_lane_history.reset(history_token)
        if is_targeted_rerun:
            raw_spec = apply_targeted_nodeids_to_run_spec(raw_spec, targeted_nodeids, targeted_lane=targeted_lane)
        elif mode == "precheck":
            commands = _precheck_commands(raw_spec.commands)
            raw_spec = replace(
                raw_spec, commands=commands,
                reasons=("mode:precheck", *(f"selected:{cmd.name}" for cmd in commands)),
            )
        return self.resolve_run_spec(spec, raw_spec)

    def start_review_checks(self, spec, plugin, *, aggregate_key, commit_sha, changed_files,
                            mode, names, base, allow_reuse, cancel_event):
        plan = self.build_run_spec(spec, plugin, aggregate_key=aggregate_key, commit_sha=commit_sha,
                                   changed_files=changed_files, mode=mode)
        if plan.executor not in ("local_sandbox", "docker_host"):
            return None
        commands = tuple(c for c in _precheck_commands(plan.commands, fallback=False) if c.name in names)
        if not commands:
            return None
        if allow_reuse and self.find_passing(spec.project_id, commit_sha=commit_sha, plan_digest=plan.plan_digest):
            return None  # The ordinary exact-plan lookup will verify this again after review.
        partial = replace(plan, commands=commands, reasons=("mode:precheck", "stage:before_review"))
        result = self.execute_spec(spec, partial, cancel_event=cancel_event, mode="precheck", allow_reuse=False)
        return _ReviewPrefix(plan.plan_digest, base, commands, result)

    def run_for_project(
        self,
        spec: ProjectSpec,
        plugin: ProjectPlugin,
        *,
        aggregate_key: str,
        commit_sha: str,
        changed_files: tuple[str, ...] = (),
        source_repo_path: str | None = None,
        mode: str = "targeted",
        allow_reuse: bool = True,
        shared_venv_dir: Path | None = None,
        cancel_event: threading.Event | None = None,
        review_prefix: _ReviewPrefix | None = None,
        base: str | None = None,
        task_id: str | None = None,
        operation_id: str | None = None,
        base_sha: str | None = None,
        integration_tree_sha: str | None = None,
        targeted_nodeids: tuple[str, ...] = (),
        targeted_lane: str | None = None,
        now: float | None = None,
    ) -> VerificationResult:
        run_spec = self.build_run_spec(
            spec,
            plugin,
            aggregate_key=aggregate_key,
            commit_sha=commit_sha,
            changed_files=changed_files,
            source_repo_path=source_repo_path,
            mode=mode,
            targeted_nodeids=targeted_nodeids,
            targeted_lane=targeted_lane,
        )
        return self.execute_spec(
            spec,
            run_spec,
            **({"_review_prefix": review_prefix, "_base": base} if review_prefix else {}),
            allow_reuse=allow_reuse,
            shared_venv_dir=shared_venv_dir,
            cancel_event=cancel_event,
            mode=mode,
            task_id=task_id,
            operation_id=operation_id,
            base_sha=base_sha or base,
            integration_tree_sha=integration_tree_sha,
            now=now,
        )

    @classmethod
    def _lane_env_key(cls, spec: ProjectSpec, run_spec: RunSpec, cmd: CheckCommand) -> str:
        """Versioned per-lane environment key combining repo identity, executor, effective image & cache key."""
        effective_image = cmd.docker_image or run_spec.docker_image
        return "v2:" + sha256_json(
            {
                "lane_env_version": 2,
                "repository_identity": run_spec.repository_identity or cls._repository_identity(spec),
                "executor": run_spec.executor,
                "docker_image": effective_image,
                "shared_cache_key": run_spec.shared_cache_key,
            }
        )

    def _lane_tree_shas(self, spec: ProjectSpec, run_spec: RunSpec) -> dict[str, str]:
        tree_shas: dict[str, str] = {}
        if not run_spec.source_repo_path or run_spec.executor == "github_actions":
            return tree_shas
        repo = Path(run_spec.source_repo_path)
        for cmd in run_spec.commands:
            if not cmd.input_paths:
                continue
            try:
                tsha = self.workspaces.subtree_hash(
                    spec.project_id, repo, run_spec.commit_sha, cmd.input_paths
                )
            except Exception:
                continue
            tree_shas[cmd.name] = tsha
        return tree_shas

    def _lane_key(self, spec, plan, cmd, tree):
        return spec.project_id, cmd.name, tree, self._lane_env_key(spec, plan, cmd), cmd.cmd_digest

    def _lookup_lane_cache(self, conn, spec, run_spec, tree_shas, run_id, now, *, exact_commit_only=False):
        hits = {}
        for cmd in run_spec.commands:
            tsha = tree_shas.get(cmd.name)
            if not tsha:
                continue
            row = conn.execute(
                "SELECT run_id, commit_sha, result_json FROM lane_cache WHERE project_id = ? AND lane_name = ? "
                "AND tree_sha = ? AND env_key = ? AND cmd_digest = ? AND created_at >= ?",
                (*self._lane_key(spec, run_spec, cmd, tsha), now - LANE_CACHE_TTL_SECONDS),
            ).fetchone()
            if row is not None and (not exact_commit_only or row["commit_sha"] == run_spec.commit_sha):
                raw = loads_strict_json(row["result_json"])
                logs = [raw.get("stdout_cas_sha256"), raw.get("stderr_cas_sha256"), raw.get("test_events_cas_sha256")]
                if any(digest and not self.db.cas.exists(digest) for digest in logs):
                    continue
                hits[cmd.name] = StepResult(
                    name=cmd.name,
                    argv=tuple(raw["argv"]),
                    exit_code=0,
                    duration_seconds=0.0,
                    cached=True,
                    reused_from_run_id=row["run_id"],
                    reuse_reason="lane_cache",
                    tree_sha=tsha,
                    stdout_cas_sha256=raw.get("stdout_cas_sha256"),
                    stderr_cas_sha256=raw.get("stderr_cas_sha256"),
                    tail_excerpt=f"[cached lane hit tree={tsha[:12]}]",
                    test_events_cas_sha256=raw.get("test_events_cas_sha256"),
                    test_summary=raw.get("test_summary") if isinstance(raw.get("test_summary"), dict) else None,
                )
                self.db.pin_cas(conn, "verification_attempt", f"{spec.project_id}:{run_id}", logs, now=now)
        return hits

    def _record_lane_cache(self, conn, spec, plan, result, tree_shas, now):
        """Publish or retire lane evidence in the same transaction as the authoritative result."""
        steps = {step.name: step for step in result.steps} if result.status != "uncertain" else {}
        for cmd in plan.commands:
            if tree := tree_shas.get(cmd.name):
                key = self._lane_key(spec, plan, cmd, tree)
                record_lane(conn, key, result.run_id, result.commit_sha, steps.get(cmd.name), now)

    def _lane_callback(self, spec, plan, digest, run_id, tree_shas, now, resume_plan=None):
        return build_lane_callback(
            self.db, spec=spec, plan=plan, digest=digest, run_id=run_id,
            tree_shas=tree_shas, lane_key_fn=self._lane_key, now=now, resume_plan=resume_plan,
            maintenance_requeue=self._maintenance_requeue,
        )

    def _pin_attempt(self, pid: str, rid: str, digests: list[str]) -> None:
        with self.db.write() as conn:
            # A timed-out drain can outlive its executor. Never recreate a settled owner.
            if not conn.execute(
                "SELECT 1 FROM verification_runs WHERE project_id=? AND run_id=? AND status='running'",
                (pid, rid),
            ).fetchone():
                raise ConflictError(f"verification attempt {rid} is no longer running")
            self.db.pin_cas(conn, "verification_attempt", f"{pid}:{rid}", digests)

    @staticmethod
    def _release_attempt(conn, pid: str, rid: str) -> None:
        conn.execute("DELETE FROM cas_pins WHERE owner_type='verification_attempt' AND owner_id=?",
                     (f"{pid}:{rid}",))

    def _dispatch_executor(
        self,
        spec: ProjectSpec,
        run_id: str,
        run_spec: RunSpec,
        *,
        shared_venv_dir: Path | None,
        cancel_event: threading.Event | None,
        cached_steps: dict[str, StepResult],
        on_step_complete: Callable[[StepResult], None] | None = None,
        capacity_priority: int = 0,
    ) -> VerificationResult:
        return dispatch_run_spec(
            run_id, run_spec, repo_slug=spec.repository_slug,
            executors={"local_sandbox": self.local_executor, "docker_host": self.docker_executor,
                       "github_actions": self.github_executor},
            on_step_complete=on_step_complete,
            cached_steps=cached_steps, shared_venv_dir=shared_venv_dir, cancel_event=cancel_event,
            capacity_priority=capacity_priority,
            capacity_gate=self.capacity_gate, pin_digests=lambda refs: self._pin_attempt(spec.project_id, run_id, refs),
        )

    def _reuse_candidate(self, plan, digest, compat_digest, now):
        """Return an exact result or active attempt, and whether lane evidence is eligible."""
        fields = dict(commit_sha=plan.commit_sha, plan_digest=digest)
        row = self._latest_ci_row(plan.project_id, **fields)
        if row is None:
            if compat_digest:
                running = self.find_running(plan.project_id, commit_sha=plan.commit_sha,
                                            plan_digest=compat_digest, now=now)
                if running:
                    return running, False
            return None, True
        if row["status"] == "passed":
            return self._read_result(row).reused_for(plan.aggregate_key, "exact_plan"), False
        if row["status"] == "running":
            return self.find_running(plan.project_id, now=now, **fields), False
        if clean_interruption(row, self.db.cas):
            # Only lane evidence can survive a restart. Never revive an older
            # exact pass or skip a real failure, uncertain result or active run.
            with self.db.read() as conn:
                for attempt in ci_rows(conn, plan.project_id, **fields, limit=-1):
                    if not clean_interruption(attempt, self.db.cas):
                        return None, attempt["status"] == "passed"
            return None, True
        # A negative or unresolved exact attempt supersedes all older lane hits too.
        return None, False

    def _reserve_run(self, spec, plan, summary, tree_shas, lookup, now, *, preverified_steps):
        """Check again in the INSERT transaction after computing lane hashes outside the writer."""
        rid = summary["run_id"]
        with self.db.publication_scope(rid) as writer:
            initial_json, parts = pack_summary(summary, writer)
            with self.db.write() as conn:
                if parts:
                    self.db.transfer_publication(conn, rid, parts)
                existing, reuse_lanes = lookup() if lookup else (None, False)
                if existing is not None:
                    return existing, {}
                ts = time.time() if now is None else now
                conn.execute(
                    "INSERT INTO verification_runs(project_id,run_id,aggregate_key,commit_sha,executor,status,"
                    "summary_json,evidence_cas_sha256,owner_id,boot_epoch,created_at,updated_at)"
                    " VALUES (?,?,?,?,?,'running',?,NULL,?,?,?,?)",
                    (spec.project_id, rid, plan.aggregate_key, plan.commit_sha, plan.executor, initial_json,
                     summary["owner_id"], summary["boot_epoch"], ts, ts),
                )
                if preverified_steps is not None:
                    # An empty merge proof permits withdrawn lanes only on this synthetic commit.
                    reuse_lanes = reuse_lanes and not preverified_steps and bool(summary.get("integration_tree_sha"))
                hits = self._lookup_lane_cache(
                    conn, spec, plan, tree_shas, rid, ts, exact_commit_only=preverified_steps is not None,
                ) if reuse_lanes else {}
                return None, hits

    def execute_spec(
        self,
        spec: ProjectSpec,
        run_spec: RunSpec,
        *,
        allow_reuse: bool = True,
        shared_venv_dir: Path | None = None,
        cancel_event: threading.Event | None = None,
        mode: str | None = None,
        preverified_steps: Mapping[str, tuple[StepResult, str, str]] | None = None,
        _review_prefix: _ReviewPrefix | None = None,
        _base: str | None = None,
        task_id: str | None = None,
        operation_id: str | None = None,
        base_sha: str | None = None,
        integration_tree_sha: str | None = None,
        capacity_priority: int = 0,
        now: float | None = None,
    ) -> VerificationResult:
        resolved_spec = self.resolve_run_spec(spec, run_spec)
        if "mode:targeted_rerun" in resolved_spec.reasons:
            mode = "targeted_rerun"
        elif "mode:precheck" in resolved_spec.reasons:
            mode = "precheck"
        if mode in ("precheck", "targeted_rerun"):
            allow_reuse = False
        plan_digest = resolved_spec.plan_digest
        # Compat for direct `execute_spec` callers that recorded an in-flight `running` row
        # with an unresolved `repository_identity=None` digest (never used for `find_passing`!).
        compat_running_digest: str | None = None
        if (
            run_spec.repository_identity is None
            and replace(resolved_spec, repository_identity=None).plan_digest == run_spec.plan_digest
        ):
            compat_running_digest = run_spec.plan_digest
        inflight_key = (spec.project_id, resolved_spec.commit_sha, plan_digest)
        inflight_owner: _InflightRun | None = None

        if allow_reuse:
            while True:
                wait_on: _InflightRun | None = None
                with self._inflight_lock:
                    existing_inflight = self._inflight.get(inflight_key)
                    if existing_inflight is not None:
                        wait_on = existing_inflight
                    else:
                        inflight_owner = _InflightRun()
                        self._inflight[inflight_key] = inflight_owner
                        break

                # The request owns cancellation. A cancelled leader wakes live peers
                # to compete for a new attempt instead of sharing its cancellation.
                while not wait_on.done.wait(timeout=0.05):
                    if cancel_event is not None and cancel_event.is_set():
                        break
                if cancel_event is not None and cancel_event.is_set():
                    return VerificationResult(
                        run_id=f"vr-{uuid.uuid4().hex[:16]}", project_id=spec.project_id,
                        aggregate_key=resolved_spec.aggregate_key, commit_sha=resolved_spec.commit_sha,
                        executor=resolved_spec.executor, status="failed", steps=(), duration_seconds=0.0,
                        error="cancelled_while_waiting_for_inflight_verification",
                    )
                if wait_on.result is not None:
                    # A forced attempt can supersede the leader while peers wait.
                    current = self._latest_ci_row(spec.project_id, commit_sha=resolved_spec.commit_sha,
                                                  plan_digest=plan_digest)
                    if current and current["run_id"] == wait_on.result.run_id:
                        return wait_on.result.reused_for(resolved_spec.aggregate_key, "inflight")

        committed_result: VerificationResult | None = None
        try:
            run_id = f"vr-{uuid.uuid4().hex[:16]}"
            owner_id = self.workspaces.owner_id
            boot_epoch = getattr(self.docker_executor, "boot_epoch", None)
            lane_env_keys = {c.name: self._lane_env_key(spec, resolved_spec, c) for c in resolved_spec.commands}
            integ_meta = {k: v for k, v in (("base_sha", base_sha), ("integration_tree_sha", integration_tree_sha)) if v}
            initial_summary = {
                "run_id": run_id, "project_id": spec.project_id, "aggregate_key": resolved_spec.aggregate_key,
                "commit_sha": resolved_spec.commit_sha, "executor": resolved_spec.executor, "status": "running",
                "steps": [], "plan_digest": plan_digest, "fail_fast": resolved_spec.fail_fast,
                "docker_image": resolved_spec.docker_image, "shared_cache_key": resolved_spec.shared_cache_key,
                "mode": mode, "reasons": list(resolved_spec.reasons), "owner_id": owner_id, "boot_epoch": boot_epoch,
                "lane_cmd_digests": {c.name: c.cmd_digest for c in resolved_spec.commands},
                "lane_env_keys": lane_env_keys, **integ_meta,
            }

            def lookup():
                return self._reuse_candidate(resolved_spec, plan_digest, compat_running_digest, now)

            tree_shas = None
            reserved_run_id: str | None = None
            while True:
                existing, _ = lookup() if allow_reuse else (None, False)
                if existing is None:
                    if tree_shas is None:
                        tree_shas = self._lane_tree_shas(spec, resolved_spec) if allow_reuse else {}
                        if tree_shas:
                            initial_summary["lane_tree_shas"] = dict(tree_shas)
                    existing, cached_steps = self._reserve_run(
                        spec, resolved_spec, initial_summary, tree_shas, lookup if allow_reuse else None, now,
                        preverified_steps=preverified_steps,
                    )
                    if existing is None:
                        reserved_run_id = run_id
                        break
                if existing.status != "running":
                    committed_result = existing
                    return existing
                # Direct observers can inspect the active run. Workers poll until it settles,
                # becomes stale, or their operation heartbeat signals cancellation.
                if cancel_event is None or cancel_event.wait(0.25):
                    return existing

            try:
                if _review_prefix and mode != "precheck":
                    completed = _review_prefix.completed(resolved_spec, _base)
                    refs = [ref for step in completed.values()
                            for ref in (step.stdout_cas_sha256, step.stderr_cas_sha256, step.test_events_cas_sha256)
                            if ref]
                    if completed and all(self.db.cas.exists(ref) for ref in refs):
                        self._pin_attempt(spec.project_id, run_id, refs)
                        cached_steps = {**cached_steps, **completed}
                if allow_reuse and mode != "full" and preverified_steps:
                    resolve_preverified_steps(
                        resolved_spec, preverified_steps, cached_steps=cached_steps, cas=self.db.cas,
                        pin_digests=lambda refs: self._pin_attempt(spec.project_id, run_id, refs),
                    )
                resume_plan = plan_checkpoint_resume(
                    self.db, spec.project_id, resolved_spec, exclude_run_id=run_id,
                    tree_shas=tree_shas or {}, cached_steps=cached_steps, allow_reuse=allow_reuse, mode=mode,
                    integration_tree_sha=integration_tree_sha, base_sha=base_sha, lane_env_keys=lane_env_keys,
                )
                result = self._dispatch_executor(
                    spec, run_id, resume_plan.execution_spec if resume_plan is not None else resolved_spec,
                    shared_venv_dir=shared_venv_dir,
                    cancel_event=cancel_event,
                    cached_steps=cached_steps,
                    on_step_complete=self._lane_callback(
                        spec, resolved_spec, plan_digest, run_id, tree_shas or {}, now, resume_plan=resume_plan,
                    ) if mode not in ("precheck", "targeted_rerun") else None,
                    capacity_priority=capacity_priority,
                )
                if (cancel_event is not None and cancel_event.is_set()
                        and self._maintenance_requeue and self._maintenance_requeue()
                        and (result.status != "passed" or any(step.cancelled for step in result.steps))):
                    return settle_maintenance_interrupted_run(
                        self.db, self.workspaces, spec.project_id, run_id,
                        initial_summary={**initial_summary, "maintenance_operation_id": operation_id},
                        result=result, now=now,
                    )
                result, resumed_checkpoints, extra_pins = finalize_resumed_result(
                    result, resolved_spec, resume_plan, cas=self.db.cas,
                    pin_digests=lambda refs: self._pin_attempt(spec.project_id, run_id, refs),
                )

                if not allow_reuse and result.status != "passed" and mode not in ("precheck", "targeted_rerun"):
                    # A forced failure invalidates older successes even on sibling commits.
                    tree_shas = self._lane_tree_shas(spec, resolved_spec)
                done_ts = time.time() if now is None else now + result.duration_seconds
                executed_names = {s.name for s in result.steps}
                skipped_lanes = [c.name for c in resolved_spec.commands if c.name not in executed_names]
                summary = {
                    **result.to_dict(),
                    "plan_digest": plan_digest, "fail_fast": resolved_spec.fail_fast,
                    "mode": mode, "skipped_lanes": skipped_lanes, "reasons": list(resolved_spec.reasons),
                    "owner_id": owner_id, "boot_epoch": boot_epoch,
                    **integ_meta,
                    **({"resumed_checkpoints": resumed_checkpoints} if resumed_checkpoints else {}),
                }
                writer = self.db.cas.with_publication_pin(lambda d: self._pin_attempt(spec.project_id, run_id, [d]))
                final_json, _ = pack_summary(summary, writer)
                step_payloads = load_step_event_payloads(self.db.cas, result)
                with self.db.write() as conn:
                    settled = conn.execute(
                        "UPDATE verification_runs SET status = ?, summary_json = ?, "
                        "evidence_cas_sha256 = ?, updated_at = ? "
                        "WHERE project_id = ? AND run_id = ? AND status = 'running'",
                        (
                            result.status,
                            final_json,
                            result.evidence_cas_sha256,
                            done_ts,
                            spec.project_id,
                            run_id,
                        ),
                    )
                    if not settled.rowcount:
                        raise ConflictError(f"verification attempt {run_id} is no longer running")
                    # Pin evidence AND all step stdout/stderr logs in `cas_pins` so GC never dangles them!
                    self.db.pin_cas(
                        conn,
                        "verification_run",
                        f"{spec.project_id}:{run_id}",
                        [*result.all_cas_digests(), *extra_pins],
                        now=done_ts,
                    )
                    self._release_attempt(conn, spec.project_id, run_id)
                    if tree_shas:
                        latest = self._latest_ci_row(spec.project_id, commit_sha=resolved_spec.commit_sha,
                                                     plan_digest=plan_digest)
                        if latest and latest["run_id"] == run_id:
                            self._record_lane_cache(conn, spec, resolved_spec, result, tree_shas, done_ts)
                    try:
                        ingest_verification_result(
                            conn,
                            result,
                            step_payloads=step_payloads,
                            task_id=task_id,
                            operation_id=operation_id,
                            base_sha=base_sha or _base,
                            integration_tree_sha=integration_tree_sha,
                            docker_image=resolved_spec.docker_image,
                            now=done_ts,
                        )
                    except Exception:
                        _LOG.warning("failed to ingest test failures for run %s", run_id, exc_info=True)
                reserved_run_id = None
            except Exception as exc:
                if reserved_run_id is not None:
                    try:
                        fail_ts = time.time() if now is None else now
                        fail_summary = {
                            **initial_summary,
                            "status": "failed",
                            "error": f"{type(exc).__name__}: {exc}"[:500],
                        }
                        with self.db.write() as conn:
                            conn.execute(
                                "UPDATE verification_runs SET status = 'failed', summary_json = ?, updated_at = ? "
                                "WHERE project_id = ? AND run_id = ? AND status = 'running'",
                                (canonical_text(fail_summary), fail_ts, spec.project_id, reserved_run_id),
                            )
                            self._release_attempt(conn, spec.project_id, reserved_run_id)
                    except Exception:
                        pass
                raise

            committed_result = result
            return result
        finally:
            if inflight_owner is not None:
                with self._inflight_lock:
                    del self._inflight[inflight_key]
                    if cancel_event is None or not cancel_event.is_set():
                        inflight_owner.result = committed_result
                    inflight_owner.done.set()

    def _existing_central_cas_digest(self, raw: Any) -> str | None:
        if not isinstance(raw, str) or len(raw) != 64:
            return None
        try:
            return raw if self.db.cas.exists(raw) else None
        except Exception:
            return None

    def normalize_external_outcome(
        self,
        run_spec: RunSpec,
        *,
        outcome: str,
        reported_result: Any = None,
        error: str | None = None,
    ) -> tuple[str, str, tuple[StepResult, ...], str | None]:
        """Validate & normalize a Pull Runner report against the authoritative `RunSpec` (pure, no DB writes)."""
        raw_res = reported_result if isinstance(reported_result, dict) else {}

        for field, expected in (("commit_sha", run_spec.commit_sha), ("plan_digest", run_spec.plan_digest)):
            if raw_res.get(field) != expected:
                raise ConflictError(f"runner report {field} does not match the claimed RunSpec")

        sanitized_steps_list: list[StepResult] = []
        raw_steps = raw_res.get("steps")
        if isinstance(raw_steps, list):
            for item in raw_steps:
                if not isinstance(item, dict):
                    continue
                try:
                    parsed = StepResult.from_dict(item)
                except Exception:
                    continue
                sanitized_steps_list.append(
                    replace(
                        parsed,
                        reused_from_run_id=None, reuse_reason=None,
                        tail_excerpt=parsed.tail_excerpt[-1200:],
                        stdout_cas_sha256=self._existing_central_cas_digest(parsed.stdout_cas_sha256),
                        stderr_cas_sha256=self._existing_central_cas_digest(parsed.stderr_cas_sha256),
                        test_events_cas_sha256=self._existing_central_cas_digest(parsed.test_events_cas_sha256),
                    )
                )
        sanitized_steps = tuple(sanitized_steps_list)

        reported_status = str(raw_res.get("status") or "").strip()
        reported_err = raw_res.get("error")
        eff_err = error or (str(reported_err) if reported_err is not None and str(reported_err).strip() else None)

        if outcome == "cancelled":
            return "cancelled", "failed", sanitized_steps, eff_err or "cancelled_by_request"

        if outcome == "uncertain" or reported_status == "uncertain":
            return "uncertain", "uncertain", sanitized_steps, eff_err or "verification_uncertain"

        if outcome == "succeeded":
            expected_names = [c.name for c in run_spec.commands]
            steps_by_name = {s.name: s for s in sanitized_steps}
            all_expected_passed = (
                (not expected_names or all(name in steps_by_name and steps_by_name[name].passed for name in expected_names))
                and all(s.passed for s in sanitized_steps)
            )
            if reported_status == "passed" and all_expected_passed:
                return "succeeded", "passed", sanitized_steps, None
            fail_reason = eff_err or (
                f"runner_reported_inconsistent_status:{reported_status or 'missing'}"
                if reported_status != "passed"
                else "runner_missing_or_failed_expected_steps"
            )
            return "failed", "failed", sanitized_steps, fail_reason

        return "failed", "failed", sanitized_steps, eff_err or "verification_failed"

    def prepare_external_result(
        self,
        run_spec: RunSpec,
        *,
        outcome: str,
        reported_result: Any = None,
        error: str | None = None,
        runner_id: str | None = None,
        operation_id: str | None = None,
        mode: str | None = None,
        task_id: str | None = None,
        base_sha: str | None = None,
        integration_tree_sha: str | None = None,
        resume_checkpoints: dict | None = None,
        now: float | None = None,
    ) -> PreparedExternalResult:
        """Validate a frozen plan and stage its evidence before the settlement transaction."""
        effective_outcome, status, sanitized_steps, eff_err = self.normalize_external_outcome(
            run_spec,
            outcome=outcome,
            reported_result=reported_result,
            error=error,
        )
        if "mode:precheck" in run_spec.reasons:
            mode = "precheck"
        elif "mode:targeted_rerun" in run_spec.reasons:
            mode = "targeted_rerun"
        raw_res = reported_result if isinstance(reported_result, dict) else {}
        ts = time.time() if now is None else float(now)
        plan_digest = run_spec.plan_digest
        run_id = f"vr-{uuid.uuid4().hex[:16]}"
        remote_run_id = str(raw_res.get("run_id") or "").strip() or None
        raw_ev = raw_res.get("evidence_cas_sha256")
        remote_evidence_sha = raw_ev.strip() if isinstance(raw_ev, str) and raw_ev.strip() else None

        integration = {k: v for k, v in (("base_sha", base_sha), ("integration_tree_sha", integration_tree_sha)) if v}
        with self.db.publication_scope(run_id) as writer:
            central_existing_ev = self._existing_central_cas_digest(remote_evidence_sha)
            if central_existing_ev is not None:
                evidence_sha = central_existing_ev
                workspace_bytes_written = int(raw_res.get("workspace_bytes_written", 0))
            else:
                ev_ref = writer.put_json(
                    {
                        "run_id": run_id,
                        "remote_run_id": remote_run_id,
                        "operation_id": operation_id,
                        "runner_id": runner_id,
                        "source": "pull_runner",
                        "project_id": run_spec.project_id,
                        "aggregate_key": run_spec.aggregate_key,
                        "commit_sha": run_spec.commit_sha,
                        "executor": run_spec.executor,
                        "plan_digest": plan_digest,
                        "plan": run_spec.to_dict(),
                        **integration,
                        "status": status,
                        "steps": [s.to_dict() for s in sanitized_steps],
                        "error": eff_err,
                        "remote_evidence_cas_sha256": remote_evidence_sha,
                    }
                )
                evidence_sha = ev_ref.sha256
                workspace_bytes_written = max(int(raw_res.get("workspace_bytes_written", 0)), ev_ref.stored_bytes)

            result = VerificationResult(
                run_id=run_id,
                project_id=run_spec.project_id,
                aggregate_key=run_spec.aggregate_key,
                commit_sha=run_spec.commit_sha,
                executor=run_spec.executor,
                status=status,
                steps=sanitized_steps,
                duration_seconds=float(raw_res.get("duration_seconds", 0.0)),
                workspace_prep_seconds=float(raw_res.get("workspace_prep_seconds", 0.0)),
                workspace_bytes_written=workspace_bytes_written,
                evidence_cas_sha256=evidence_sha,
                error=eff_err,
            )
            executed_names = {s.name for s in sanitized_steps}
            skipped_lanes = [c.name for c in run_spec.commands if c.name not in executed_names]
            owner_id = str(runner_id).strip() if runner_id and str(runner_id).strip() else "pull-runner"
            summary: dict[str, Any] = {
                **result.to_dict(), **integration,
                "plan_digest": plan_digest,
                "fail_fast": run_spec.fail_fast,
                "mode": mode,
                "skipped_lanes": skipped_lanes,
                "reasons": list(run_spec.reasons),
                "owner_id": owner_id,
                "source": "pull_runner",
                "operation_id": operation_id,
                "remote_run_id": remote_run_id,
            }
            if resume_checkpoints is not None:
                summary.update(reconciled_at=ts, resume_checkpoints=resume_checkpoints,
                               docker_image=run_spec.docker_image, shared_cache_key=run_spec.shared_cache_key)
            if remote_evidence_sha and remote_evidence_sha != evidence_sha:
                summary["remote_evidence_cas_sha256"] = remote_evidence_sha

            summary_json, parts = pack_summary(summary, writer)
            staged = parts if central_existing_ev else (*parts, evidence_sha)
            step_payloads = load_step_event_payloads(self.db.cas, result)
            return PreparedExternalResult(
                result,
                effective_outcome,
                owner_id,
                ts,
                summary_json,
                staged,
                step_payloads=step_payloads,
                task_id=task_id, base_sha=base_sha, integration_tree_sha=integration_tree_sha,
                operation_id=operation_id,
                docker_image=run_spec.docker_image,
            )

    @contextmanager
    def staged_external_result(self, run_spec, **kwargs):
        """Keep the prepared result covered until the caller commits its settlement."""
        prepared = self.prepare_external_result(run_spec, **kwargs)
        with self.db.publication_scope(prepared.result.run_id):
            yield prepared

    def insert_external_result(self, conn: sqlite3.Connection, prepared: PreparedExternalResult) -> None:
        """Publish prewritten central CAS evidence in the caller's settlement transaction."""
        result = prepared.result
        if prepared.publication_digests:
            self.db.transfer_publication(conn, result.run_id, prepared.publication_digests)
        conn.execute(
            "INSERT INTO verification_runs("
            "project_id, run_id, aggregate_key, commit_sha, executor, status, "
            "summary_json, evidence_cas_sha256, owner_id, boot_epoch, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)",
            (result.project_id, result.run_id, result.aggregate_key, result.commit_sha,
             result.executor, result.status, prepared.summary_json, result.evidence_cas_sha256,
             prepared.owner_id, prepared.timestamp, prepared.timestamp),
        )
        self.db.pin_cas(
            conn, "verification_run", f"{result.project_id}:{result.run_id}",
            result.all_cas_digests(), now=prepared.timestamp,
        )
        try:
            ingest_verification_result(
                conn,
                result,
                step_payloads=prepared.step_payloads,
                task_id=prepared.task_id,
                operation_id=prepared.operation_id,
                base_sha=prepared.base_sha,
                integration_tree_sha=prepared.integration_tree_sha,
                docker_image=prepared.docker_image,
                now=prepared.timestamp,
            )
        except Exception:
            _LOG.warning("failed to ingest external test failures for run %s", result.run_id, exc_info=True)

    def record_external_result(
        self,
        spec: ProjectSpec,
        run_spec: RunSpec,
        *,
        outcome: str,
        reported_result: Any = None,
        error: str | None = None,
        runner_id: str | None = None,
        operation_id: str | None = None,
        mode: str | None = None,
        task_id: str | None = None,
        base_sha: str | None = None,
        integration_tree_sha: str | None = None,
        now: float | None = None,
    ) -> VerificationResult:
        if spec.project_id != run_spec.project_id:
            raise ValidationError("external RunSpec project mismatch")
        # Older in-process prechecks supplied only the commit. Their mode
        # excludes them from every authoritative CI lookup.
        if "mode:precheck" in run_spec.reasons and isinstance(reported_result, dict):
            reported_result = {"plan_digest": run_spec.plan_digest, **reported_result}
        with self.staged_external_result(
            run_spec, outcome=outcome, reported_result=reported_result, error=error,
            runner_id=runner_id, operation_id=operation_id, mode=mode, now=now,
            task_id=task_id, base_sha=base_sha, integration_tree_sha=integration_tree_sha,
        ) as prepared:
            with self.db.write() as conn:
                self.insert_external_result(conn, prepared)
        return prepared.result

    def _latest_ci_row(self, project_id, *, commit_sha, plan_digest=None, aggregate_key=None):
        with self.db.read() as conn:
            return ci_rows(conn, project_id, commit_sha=commit_sha, plan_digest=plan_digest,
                           aggregate_key=aggregate_key).fetchone()

    def find_passing(
        self,
        project_id: str,
        *,
        commit_sha: str,
        plan_digest: str | None = None,
    ) -> VerificationResult | None:
        row = self._latest_ci_row(project_id, commit_sha=commit_sha, plan_digest=plan_digest)
        return self._read_result(row) if row and row["status"] == "passed" else None

    def find_running(
        self,
        project_id: str,
        *,
        commit_sha: str,
        plan_digest: str | None = None,
        aggregate_key: str | None = None,
        max_age_seconds: float | None = None,
        now: float | None = None,
    ) -> VerificationResult | None:
        """Return an active in-flight `running` verification matching `(project_id, commit_sha, plan_digest)`."""
        ts = time.time() if now is None else now
        age_limit = self._stale_running_seconds if max_age_seconds is None else float(max_age_seconds)
        row = self._latest_ci_row(project_id, commit_sha=commit_sha, plan_digest=plan_digest,
                                  aggregate_key=aggregate_key)
        if not row or row["status"] != "running" or (age_limit > 0 and row["updated_at"] < ts - age_limit):
            return None
        return self._read_result(row)

    def _classify_running_runs(
        self,
        *,
        owner_id: str | None = None,
        current_boot_epoch: str | None = None,
        managed_containers: list[dict[str, str]] | None = None,
        now: float | None = None,
    ) -> tuple[set[str], list[tuple[str, str, dict[str, Any], str]]]:
        """Classify `status='running'` rows into truly live run IDs vs dead/orphaned runs.

        Cross-checks:
        - Run `owner_id` & `boot_epoch` against the current process (`self.workspaces.owner_id`
          and `self.docker_executor.boot_epoch`).
        - Live managed Docker containers owned by this `owner_id` (distinguishing current boot
          from prior crashed boots).
        - Active unexpired worker leases in `operations` (protecting live external/multi-worker runs).
        """
        eff_owner = owner_id if owner_id is not None else self.workspaces.owner_id
        eff_boot = (
            current_boot_epoch
            if current_boot_epoch is not None
            else getattr(self.docker_executor, "boot_epoch", None)
        )
        ts = time.time() if now is None else float(now)

        current_boot_container_runs: set[str] = set()
        prior_boot_container_runs: set[str] = set()
        for entry in managed_containers or ():
            rid = str(entry.get("run_id") or "").strip()
            epoch = str(entry.get("boot_epoch") or "").strip()
            if not rid:
                continue
            if eff_boot and epoch == eff_boot:
                current_boot_container_runs.add(rid)
            else:
                prior_boot_container_runs.add(rid)

        with self.db.read() as conn:
            running_rows = conn.execute(
                "SELECT * FROM verification_runs WHERE status = 'running'"
            ).fetchall()
            if not running_rows:
                return set(), []
            op_rows = conn.execute(
                "SELECT project_id, aggregate_key, worker_id, lease_until "
                "FROM operations WHERE state IN ('running', 'cancel_requested')"
            ).fetchall()

        active_op_keys: set[tuple[str, str]] = set()
        expired_op_keys: set[tuple[str, str]] = set()
        for op in op_rows:
            key = (str(op["project_id"]), str(op["aggregate_key"]))
            lease_until = op["lease_until"]
            if lease_until is not None and float(lease_until) > ts:
                active_op_keys.add(key)
            else:
                expired_op_keys.add(key)

        active_run_ids: set[str] = set()
        dead_runs: list[tuple[str, str, dict[str, Any], str]] = []
        for row in running_rows:
            pid = str(row["project_id"])
            rid = str(row["run_id"])
            agg = str(row["aggregate_key"])
            executor = str(row["executor"])
            updated_at = float(row["updated_at"] or 0.0)
            try:
                raw_summary = unpack_summary(row["summary_json"], self.db.cas)
                summary: dict[str, Any] = dict(raw_summary) if isinstance(raw_summary, dict) else {}
            except Exception:
                summary = {}
            row_cols = row.keys()
            row_owner = (row["owner_id"] if "owner_id" in row_cols else None) or summary.get("owner_id")
            row_boot = (row["boot_epoch"] if "boot_epoch" in row_cols else None) or summary.get("boot_epoch")
            row_owner_str = str(row_owner).strip() if row_owner else None
            row_boot_str = str(row_boot).strip() if row_boot else None
            has_active_op = (pid, agg) in active_op_keys

            # 1. Current live boot of this owner (or backed by a current-boot container)
            if (row_owner_str == eff_owner and eff_boot and row_boot_str == eff_boot) or (
                rid in current_boot_container_runs
            ):
                active_run_ids.add(rid)
                continue

            # 2. Crashed prior boot of THIS owner (or tied to a prior-boot container of this owner)
            if (row_owner_str == eff_owner) or (rid in prior_boot_container_runs):
                dead_runs.append((pid, rid, summary, "interrupted_by_restart"))
                continue

            # 3. Different owner (multi-worker / external host sharing SQLite)
            if row_owner_str is not None:
                if has_active_op:
                    active_run_ids.add(rid)
                    continue
                if executor == "github_actions" and (
                    self._stale_running_seconds <= 0 or (ts - updated_at) <= self._stale_running_seconds
                ):
                    active_run_ids.add(rid)
                    continue
                if (pid, agg) in expired_op_keys or (
                    self._stale_running_seconds > 0 and (ts - updated_at) > self._stale_running_seconds
                ):
                    dead_runs.append((pid, rid, summary, "interrupted_stale_run"))
                continue

            # 4. Legacy unowned row (no owner_id recorded)
            if has_active_op:
                active_run_ids.add(rid)
                continue
            if executor == "github_actions" and (
                self._stale_running_seconds <= 0 or (ts - updated_at) <= self._stale_running_seconds
            ):
                active_run_ids.add(rid)
                continue
            dead_runs.append((pid, rid, summary, "interrupted_by_restart"))

        return active_run_ids, dead_runs

    def active_running_run_ids(
        self,
        *,
        owner_id: str | None = None,
        current_boot_epoch: str | None = None,
        managed_containers: list[dict[str, str]] | None = None,
        now: float | None = None,
    ) -> set[str]:
        """Return only truly live `running` verification run IDs (excluding dead prior boots/orphans)."""
        active_run_ids, _ = self._classify_running_runs(
            owner_id=owner_id,
            current_boot_epoch=current_boot_epoch,
            managed_containers=managed_containers,
            now=now,
        )
        return active_run_ids

    def reconcile_running_runs(
        self,
        *,
        owner_id: str | None = None,
        current_boot_epoch: str | None = None,
        managed_containers: list[dict[str, str]] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Mark dead/orphaned `running` verification runs as `failed` and return truly live run IDs."""
        ts = time.time() if now is None else float(now)
        active_run_ids, dead_runs = self._classify_running_runs(
            owner_id=owner_id,
            current_boot_epoch=current_boot_epoch,
            managed_containers=managed_containers,
            now=ts,
        )
        interrupted = settle_interrupted_runs(self.db, self.workspaces, dead_runs, now=ts, prune_orphans=True)
        return {
            "active_run_ids": sorted(active_run_ids),
            "interrupted_run_ids": sorted(interrupted),
        }

    def latest_for_head(
        self, project_id: str, aggregate_key: str, commit_sha: str
    ) -> VerificationResult | None:
        row = self._latest_ci_row(project_id, commit_sha=commit_sha, aggregate_key=aggregate_key)
        return self._read_result(row) if row else None

    def latest_for_commit(self, project_id: str, commit_sha: str) -> VerificationResult | None:
        """Return most recent verification run for `commit_sha` across any aggregate_key."""
        row = self._latest_ci_row(project_id, commit_sha=commit_sha)
        return self._read_result(row) if row else None

    def _read_result(self, row: sqlite3.Row) -> VerificationResult:
        summary = unpack_summary(row["summary_json"], self.db.cas)
        steps = tuple(StepResult.from_dict(s) for s in summary.get("steps", []))
        return VerificationResult(
            run_id=row["run_id"],
            project_id=row["project_id"],
            aggregate_key=row["aggregate_key"],
            commit_sha=row["commit_sha"],
            executor=row["executor"],
            status=row["status"],
            steps=steps,
            duration_seconds=float(summary.get("duration_seconds", 0.0)),
            workspace_prep_seconds=float(summary.get("workspace_prep_seconds", 0.0)),
            workspace_bytes_written=int(summary.get("workspace_bytes_written", 0)),
            evidence_cas_sha256=row["evidence_cas_sha256"],
            error=summary.get("error"),
        )
