"""Host-side live-event harvesting and fail-closed file-level pytest checkpoint resume.

Responsibilities:
- Harvest leftover `<workspace_dir>/live-events/<run_id>/<lane>/events/` streams during
  startup crash/restart reconciliation (`reconcile_running_runs`).
- Compute strictly fail-closed file-level completion proofs (zero failures, zero collect
  errors, zero worker crashes, zero malformed lines, every collected nodeid in a file
  explicitly passed/skipped/xfail with zero interrupted/not_run).
- Plan file-level checkpoint resume for an immediately following authoritative run on
  the exact same `(project_id, commit_sha, plan_digest)`, or via fail-closed
  `integration_tree_sha` + `base_sha` matching across synthetic merge-preview retries,
  verifying no unrecovered real failure precedes the restart interruption and rewriting
  only eligible pytest lanes.
- Finalize dual-segment audit provenance and restore canonical command argv/digests so
  `lane_cache` and CAS pinning remain consistent.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import time
import uuid
from collections.abc import Callable, Iterable
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ..core.cas import ContentStore
from ..core.contracts import CheckCommand, RunSpec, StepResult, VerificationResult
from ..core.db import StateDB
from ..core.errors import ConflictError, ValidationError
from ..core.schema import DEFAULT_JSON_MAX_BYTES, loads_strict_json
from ..core.test_events import parse_pytest_events_dir
from ..executors.pytest_events_runtime import is_pytest_command
from .targeted_rerun import rewrite_command_for_targeted_nodeids, validate_targeted_nodeids
from .verification_summary import pack_summary, unpack_summary

_LOG = logging.getLogger(__name__)

ELASTIC_WITHDRAW_ERROR = "interrupted_by_elastic_withdraw"

_CI_ROWS = "coalesce(json_extract(summary_json, '$.mode'), '') NOT IN ('precheck', 'targeted_rerun')"
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}\Z")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True)
class ResumedLanePlan:
    lane: str
    from_run_id: str
    prior_events_cas_sha256: str
    completed_test_files: tuple[str, ...]
    remaining_test_files: tuple[str, ...]
    original_cmd: CheckCommand
    rewritten_cmd: CheckCommand
    collected_count: int
    completed_nodeids_count: int


@dataclass(frozen=True)
class CheckpointResumePlan:
    from_run_id: str
    execution_spec: RunSpec
    resumed_lanes: dict[str, ResumedLanePlan]


def _is_safe_py_file(path: Any) -> bool:
    if not isinstance(path, str):
        return False
    raw = path.strip()
    if not raw or raw != path:
        return False
    if "::" in raw or not raw.endswith(".py"):
        return False
    if raw.startswith(("/", "-")) or _CONTROL_CHARS_RE.search(raw):
        return False
    return ".." not in Path(raw).parts


def compute_file_level_checkpoint(
    ev_summary: dict[str, Any] | None,
    cas_payload: dict[str, Any] | None,
) -> tuple[list[str], list[str], int, int] | None:
    """Compute strictly fail-closed `(completed_files, remaining_files, collected_count, completed_nodeids)`."""
    if not isinstance(ev_summary, dict) or not isinstance(cas_payload, dict):
        return None
    if ev_summary.get("capture_status") not in ("partial", "complete"):
        return None
    if (
        int(ev_summary.get("collect_errors") or 0) != 0
        or int(ev_summary.get("failed") or 0) != 0
        or int(ev_summary.get("worker_crashes") or 0) != 0
        or int(ev_summary.get("malformed_lines") or 0) != 0
    ):
        return None
    if ev_summary.get("internal_error") or cas_payload.get("worker_downs"):
        return None

    raw_collected = cas_payload.get("collected_nodeids")
    if not isinstance(raw_collected, list) or not raw_collected:
        return None
    collected_nodeids = [str(n) for n in raw_collected if isinstance(n, str) and n.strip()]
    expected_collected = int(ev_summary.get("collected") or 0)
    if not collected_nodeids or len(collected_nodeids) != expected_collected:
        return None

    file_to_nodeids: dict[str, list[str]] = {}
    file_order: list[str] = []
    for nid in collected_nodeids:
        file_part = nid.split("::", 1)[0]
        if not _is_safe_py_file(file_part):
            return None
        if file_part not in file_to_nodeids:
            file_to_nodeids[file_part] = []
            file_order.append(file_part)
        file_to_nodeids[file_part].append(nid)

    passed_set = {str(n) for n in (cas_payload.get("passed_nodeids") or ()) if isinstance(n, str)}
    skipped_set = {str(n) for n in (cas_payload.get("skipped_nodeids") or ()) if isinstance(n, str)}
    xfail_set = {str(n) for n in (cas_payload.get("xfail_nodeids") or ()) if isinstance(n, str)}
    failed_set = {str(n) for n in (cas_payload.get("failed_nodeids") or ()) if isinstance(n, str)}
    if failed_set:
        return None
    interrupted_set = {
        str(it.get("nodeid"))
        for it in (cas_payload.get("interrupted_tests") or ())
        if isinstance(it, dict) and isinstance(it.get("nodeid"), str) and it.get("nodeid")
    }
    not_run_set = {str(n) for n in (cas_payload.get("not_run_nodeids") or ()) if isinstance(n, str)}

    cleanly_completed = (passed_set | skipped_set | xfail_set) - failed_set - interrupted_set - not_run_set

    completed_test_files: list[str] = []
    remaining_test_files: list[str] = []
    completed_nodeids_count = 0
    for fpath in file_order:
        nids = file_to_nodeids[fpath]
        if nids and all(
            (nid in cleanly_completed)
            and (nid not in failed_set)
            and (nid not in interrupted_set)
            and (nid not in not_run_set)
            for nid in nids
        ):
            completed_test_files.append(fpath)
            completed_nodeids_count += len(nids)
        else:
            remaining_test_files.append(fpath)

    return completed_test_files, remaining_test_files, len(collected_nodeids), completed_nodeids_count


def _read_lane_meta(lane_dir: Path) -> tuple[str | None, str | None]:
    meta_path = lane_dir / "meta.json"
    if not meta_path.is_file() or meta_path.is_symlink():
        return None, None
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return None, None
    if not isinstance(raw, dict):
        return None, None
    lane = str(raw.get("lane") or "").strip() or None
    cmd_digest = str(raw.get("cmd_digest") or "").strip() or None
    return lane, cmd_digest


def harvest_run_live_events(
    workspaces: Any,
    run_id: str,
    summary: dict[str, Any],
    *,
    error_code: str,
    cas: ContentStore,
) -> tuple[dict[str, dict[str, Any]], tuple[str, ...], Path | None]:
    """Harvest leftover `<workspace_dir>/live-events/<run_id>` lanes into CAS checkpoints."""
    live_run_dir_fn = getattr(workspaces, "live_events_run_dir", None)
    if not callable(live_run_dir_fn):
        return {}, (), None
    try:
        run_dir = Path(live_run_dir_fn(run_id))
    except Exception:
        return {}, (), None
    if run_dir.is_symlink() or not run_dir.is_dir():
        return {}, (), None

    if error_code != "interrupted_by_restart" or summary.get("mode") in ("precheck", "targeted_rerun"):
        return {}, (), run_dir

    planned_cmd_digests = (
        summary.get("lane_cmd_digests") if isinstance(summary.get("lane_cmd_digests"), dict) else {}
    )
    planned_tree_shas = (
        summary.get("lane_tree_shas") if isinstance(summary.get("lane_tree_shas"), dict) else {}
    )
    planned_env_keys = (
        summary.get("lane_env_keys") if isinstance(summary.get("lane_env_keys"), dict) else {}
    )

    checkpoints: dict[str, dict[str, Any]] = {}
    digests: list[str] = []
    try:
        lane_dirs = sorted(run_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return {}, (), run_dir

    for lane_dir in lane_dirs:
        if lane_dir.is_symlink() or not lane_dir.is_dir():
            continue
        events_dir = lane_dir / "events"
        if events_dir.is_symlink() or not events_dir.is_dir():
            continue
        meta_lane, meta_cmd_digest = _read_lane_meta(lane_dir)
        lane = meta_lane or lane_dir.name
        planned_digest = planned_cmd_digests.get(lane)
        cmd_digest = meta_cmd_digest or (str(planned_digest) if isinstance(planned_digest, str) else None)
        raw_tree = planned_tree_shas.get(lane)
        tree_sha = str(raw_tree) if isinstance(raw_tree, str) and raw_tree else None
        raw_env_key = planned_env_keys.get(lane)
        env_key = str(raw_env_key) if isinstance(raw_env_key, str) and raw_env_key else None

        ev_summary, cas_payload = parse_pytest_events_dir(
            events_dir,
            step_name=lane,
            exit_code=-9,
            timed_out=False,
            cancelled=False,
            oom_killed=None,
        )
        computed = compute_file_level_checkpoint(ev_summary, cas_payload)
        if computed is None or cas_payload is None:
            continue
        completed_files, remaining_files, collected_count, completed_nodeids_count = computed
        ref = cas.put_json(cas_payload)
        digests.append(ref.sha256)
        cp: dict[str, Any] = {
            "lane": lane,
            "events_cas_sha256": ref.sha256,
            "completed_test_files": completed_files,
            "remaining_test_files": remaining_files,
            "collected_count": collected_count,
            "completed_nodeids_count": completed_nodeids_count,
            "tree_sha": tree_sha,
            "cmd_digest": cmd_digest,
        }
        if env_key is not None:
            cp["env_key"] = env_key
        checkpoints[lane] = cp

    return checkpoints, tuple(dict.fromkeys(digests)), run_dir


def cleanup_live_events_runs(run_dirs: Iterable[Path]) -> None:
    """Remove harvested `<workspace_dir>/live-events/<run_id>` directories after DB commit."""
    for path in run_dirs:
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            _LOG.warning("Failed to remove harvested live-events dir %s", path, exc_info=True)


def settle_interrupted_runs(db, workspaces, dead_runs, *, now, prune_orphans=False):
    """Stage checkpoints before the write lock and remove live streams only after commit."""
    interrupted = []
    orphan_attempt = (
        "owner_type = 'verification_attempt' AND owner_id NOT IN ("
        "SELECT project_id || ':' || run_id FROM verification_runs WHERE status = 'running')"
    )
    if not dead_runs:
        with db.read() as conn:
            if not prune_orphans or not conn.execute(f"SELECT 1 FROM cas_pins WHERE {orphan_attempt} LIMIT 1").fetchone():
                return []
    harvested_live_dirs: list[Path] = []
    with ExitStack() as publications:
        reconciled = []
        for pid, rid, summary, error_code in dead_runs:
            updated = {**summary, "status": "failed", "error": error_code, "finished_at": now, "reconciled_at": now}
            if summary.get("error"):
                updated["lane_reuse_blocked"] = True
            owner = uuid.uuid4().hex
            writer = publications.enter_context(db.publication_scope(owner))
            checkpoints, cp_digests, live_dir = harvest_run_live_events(
                workspaces, rid, summary, error_code=error_code, cas=writer,
            )
            if checkpoints:
                updated["resume_checkpoints"] = checkpoints
            text, parts = pack_summary(updated, writer)
            reconciled.append((pid, rid, text, owner, (*parts, *cp_digests), cp_digests, live_dir))
        with db.write() as conn:
            for pid, rid, summary_json, owner, pub_digests, cp_digests, live_dir in reconciled:
                if pub_digests:
                    db.transfer_publication(conn, owner, pub_digests)
                # A step can fail or a user can request cancellation between
                # classification and settlement. Keep the veto in the hot row.
                res = conn.execute(
                    "UPDATE verification_runs SET status='failed', summary_json=CASE "
                    "WHEN json_extract(summary_json,'$.lane_reuse_blocked') OR EXISTS ("
                    "SELECT 1 FROM operations o WHERE o.project_id=verification_runs.project_id "
                    "AND o.aggregate_key=verification_runs.aggregate_key AND o.state='cancel_requested') "
                    "THEN json_set(?,'$.lane_reuse_blocked',1) ELSE ? END, updated_at=? "
                    "WHERE project_id = ? AND run_id = ? AND status = 'running'",
                    (summary_json, summary_json, now, pid, rid),
                )
                if res.rowcount > 0:
                    interrupted.append(rid)
                    if cp_digests:
                        db.pin_cas(conn, "verification_run", f"{pid}:{rid}", cp_digests, now=now)
                    if live_dir is not None:
                        harvested_live_dirs.append(live_dir)
                    if not prune_orphans:
                        conn.execute("DELETE FROM cas_pins WHERE owner_type='verification_attempt' AND owner_id=?",
                                     (f"{pid}:{rid}",))
            if prune_orphans:
                conn.execute(f"DELETE FROM cas_pins WHERE {orphan_attempt}")
    cleanup_live_events_runs(harvested_live_dirs)
    return interrupted


def failed_before_interrupt(step: StepResult) -> bool:
    """An interrupted pytest process can already have reported a real failure."""
    if not step.cancelled:
        return not step.passed
    counts = step.test_summary or {}
    return bool(step.timed_out or step.oom_killed or any(
        counts.get(key) for key in ("failed", "collect_errors", "worker_crashes", "internal_error")
    ))


def settle_maintenance_interrupted_run(
    db, workspaces, project_id, run_id, *, initial_summary, result: VerificationResult, now=None,
) -> VerificationResult:
    """Keep the original plan and its completed lanes, excluding cancelled step results."""
    ts = time.time() if now is None else now + result.duration_seconds
    error = "interrupted_by_restart"
    # Also cover injected executors that do not publish incremental step callbacks.
    if result.status == "uncertain" or any(failed_before_interrupt(step) for step in result.steps):
        initial_summary = {**initial_summary, "lane_reuse_blocked": 1}
    if not settle_interrupted_runs(db, workspaces, [(project_id, run_id, initial_summary, error)], now=ts):
        raise ConflictError(f"verification attempt {run_id} is no longer running")
    return replace(result, status="failed", steps=(), evidence_cas_sha256=None, error=error)


def _is_clean_restart_base(row_status: str, summary: dict[str, Any]) -> bool:
    if row_status != "failed":
        return False
    if summary.get("error") not in ("interrupted_by_restart", ELASTIC_WITHDRAW_ERROR):
        return False
    if summary.get("reconciled_at") is None:
        return False
    if summary.get("lane_reuse_blocked") or summary.get("cancelled"):
        return False
    if summary.get("mode") in ("precheck", "targeted_rerun"):
        return False
    raw_steps = summary.get("steps")
    if isinstance(raw_steps, list):
        for step in raw_steps:
            if not isinstance(step, dict):
                return False
            if (
                int(step.get("exit_code", 0)) != 0
                or bool(step.get("timed_out"))
                or bool(step.get("cancelled"))
                or step.get("oom_killed") is True
            ):
                return False
    elif raw_steps is not None:
        return False
    return True


def _is_clean_restart_interruption(row_status: str, summary: dict[str, Any], plan_digest: str) -> bool:
    return _is_clean_restart_base(row_status, summary) and summary.get("plan_digest") == plan_digest


def _is_clean_integration_restart_interruption(
    row_status: str,
    summary: dict[str, Any],
    resolved_spec: RunSpec,
    *,
    integration_tree_sha: str,
    base_sha: str,
) -> bool:
    if not _is_clean_restart_base(row_status, summary):
        return False
    if summary.get("integration_tree_sha") != integration_tree_sha:
        return False
    if summary.get("base_sha") != base_sha:
        return False
    if summary.get("executor") != resolved_spec.executor:
        return False
    if summary.get("fail_fast") != resolved_spec.fail_fast:
        return False
    if "docker_image" in summary and summary.get("docker_image") != resolved_spec.docker_image:
        return False
    if "shared_cache_key" in summary and summary.get("shared_cache_key") != resolved_spec.shared_cache_key:
        return False
    return True


def _validate_lane_checkpoint(
    cmd: CheckCommand,
    cp: Any,
    *,
    tree_shas: dict[str, str],
    cas: ContentStore,
    lane_env_keys: dict[str, str] | None = None,
    require_tree_sha: bool = False,
) -> tuple[str, tuple[str, ...], tuple[str, ...], int, int] | None:
    if not isinstance(cp, dict):
        return None
    if cp.get("lane") != cmd.name:
        return None
    if cp.get("cmd_digest") != cmd.cmd_digest:
        return None
    cp_tree = cp.get("tree_sha")
    cur_tree = tree_shas.get(cmd.name)
    if require_tree_sha:
        if (
            not isinstance(cp_tree, str)
            or not cp_tree
            or not isinstance(cur_tree, str)
            or not cur_tree
            or cur_tree != cp_tree
        ):
            return None
    elif cp_tree is not None and cur_tree != cp_tree:
        return None
    cp_env = cp.get("env_key")
    if cp_env is not None or require_tree_sha:
        cur_env = lane_env_keys.get(cmd.name) if isinstance(lane_env_keys, dict) else None
        if (
            not isinstance(cp_env, str)
            or not cp_env
            or not isinstance(cur_env, str)
            or not cur_env
            or cur_env != cp_env
        ):
            return None
    ev_sha = cp.get("events_cas_sha256")
    if not isinstance(ev_sha, str) or not _DIGEST_RE.fullmatch(ev_sha):
        return None
    try:
        if not cas.exists(ev_sha):
            return None
    except Exception:
        return None

    raw_completed = cp.get("completed_test_files")
    raw_remaining = cp.get("remaining_test_files")
    if not isinstance(raw_completed, list) or not isinstance(raw_remaining, list):
        return None
    if not raw_completed or not raw_remaining:
        return None
    if not all(_is_safe_py_file(f) for f in raw_completed) or not all(_is_safe_py_file(f) for f in raw_remaining):
        return None
    if len(set(raw_completed)) != len(raw_completed) or len(set(raw_remaining)) != len(raw_remaining):
        return None
    if not set(raw_completed).isdisjoint(set(raw_remaining)):
        return None
    try:
        completed = validate_targeted_nodeids(raw_completed)
        remaining = validate_targeted_nodeids(raw_remaining)
    except ValidationError:
        return None
    if len(completed) != len(raw_completed) or len(remaining) != len(raw_remaining):
        return None
    try:
        collected_count = int(cp.get("collected_count") or 0)
        completed_nodeids_count = int(cp.get("completed_nodeids_count") or 0)
    except (TypeError, ValueError, OverflowError):
        return None
    if collected_count <= 0 or completed_nodeids_count <= 0 or completed_nodeids_count >= collected_count:
        return None
    return ev_sha, completed, remaining, collected_count, completed_nodeids_count


def _unpack_unblocked_summary(raw_summary: str, cas: ContentStore) -> dict[str, Any] | None:
    try:
        hot = loads_strict_json(
            raw_summary, max_bytes=max(len(raw_summary.encode("utf-8")), DEFAULT_JSON_MAX_BYTES)
        )
        if not isinstance(hot, dict) or hot.get("lane_reuse_blocked"):
            return None
        summary = unpack_summary(raw_summary, cas) if "summary_parts" in hot else hot
    except Exception:
        return None
    if not isinstance(summary, dict) or summary.get("lane_reuse_blocked"):
        return None
    return summary


def _select_resume_source(
    db: StateDB,
    project_id: str,
    resolved_spec: RunSpec,
    *,
    exclude_run_id: str,
    integration_tree_sha: str | None,
    base_sha: str | None,
) -> tuple[str, dict[str, Any], bool] | None:
    """Resolve the prior restart row and checkpoints via exact plan or integration_tree fallback."""
    plan_digest = resolved_spec.plan_digest
    use_integration = False
    with db.read() as conn:
        rows = conn.execute(
            "SELECT run_id, status, summary_json FROM verification_runs "
            "WHERE project_id = ? AND commit_sha = ? AND run_id != ? "
            "AND json_extract(summary_json, '$.plan_digest') = ? "
            f"AND {_CI_ROWS} ORDER BY created_at DESC, rowid DESC",
            (project_id, resolved_spec.commit_sha, exclude_run_id, plan_digest),
        ).fetchall()
        if (
            not rows
            and isinstance(integration_tree_sha, str)
            and integration_tree_sha.strip()
            and isinstance(base_sha, str)
            and base_sha.strip()
        ):
            rows = conn.execute(
                "SELECT run_id, status, summary_json FROM verification_runs "
                "WHERE project_id = ? AND aggregate_key = ? AND run_id != ? "
                "AND json_extract(summary_json, '$.integration_tree_sha') = ? "
                f"AND {_CI_ROWS} ORDER BY created_at DESC, rowid DESC",
                (project_id, resolved_spec.aggregate_key, exclude_run_id, integration_tree_sha),
            ).fetchall()
            use_integration = True
    if not rows:
        return None

    prev = rows[0]
    prev_summary = _unpack_unblocked_summary(prev["summary_json"], db.cas)
    if prev_summary is None:
        return None
    if use_integration:
        assert integration_tree_sha is not None and base_sha is not None
        if not _is_clean_integration_restart_interruption(
            str(prev["status"]),
            prev_summary,
            resolved_spec,
            integration_tree_sha=integration_tree_sha,
            base_sha=base_sha,
        ):
            return None
    elif not _is_clean_restart_interruption(str(prev["status"]), prev_summary, plan_digest):
        return None

    raw_checkpoints = prev_summary.get("resume_checkpoints")
    if not isinstance(raw_checkpoints, dict) or not raw_checkpoints:
        return None

    # Fail closed if any unrecovered non-restart failure precedes this restart interruption.
    for older in rows[1:]:
        older_status = str(older["status"])
        if use_integration:
            assert integration_tree_sha is not None and base_sha is not None
            older_summary = _unpack_unblocked_summary(older["summary_json"], db.cas)
            if older_summary is None:
                return None
            if older_status == "passed":
                if (
                    older_summary.get("integration_tree_sha") == integration_tree_sha
                    and older_summary.get("base_sha") == base_sha
                ):
                    break
                continue
            if older_status != "failed":
                return None
            if not _is_clean_integration_restart_interruption(
                older_status,
                older_summary,
                resolved_spec,
                integration_tree_sha=integration_tree_sha,
                base_sha=base_sha,
            ):
                return None
        else:
            if older_status == "passed":
                break
            if older_status != "failed":
                return None
            older_summary = _unpack_unblocked_summary(older["summary_json"], db.cas)
            if older_summary is None:
                return None
            if not _is_clean_restart_interruption(older_status, older_summary, plan_digest):
                return None

    return str(prev["run_id"]), raw_checkpoints, use_integration


def plan_checkpoint_resume(
    db: StateDB,
    project_id: str,
    resolved_spec: RunSpec,
    *,
    exclude_run_id: str,
    tree_shas: dict[str, str],
    cached_steps: dict[str, StepResult],
    allow_reuse: bool,
    mode: str | None,
    integration_tree_sha: str | None = None,
    base_sha: str | None = None,
    lane_env_keys: dict[str, str] | None = None,
) -> CheckpointResumePlan | None:
    """Plan fail-closed file-level pytest checkpoint resume from an immediately preceding restart."""
    if not allow_reuse or mode in ("precheck", "targeted_rerun"):
        return None
    if resolved_spec.executor not in ("local_sandbox", "docker_host"):
        return None

    source = _select_resume_source(
        db,
        project_id,
        resolved_spec,
        exclude_run_id=exclude_run_id,
        integration_tree_sha=integration_tree_sha,
        base_sha=base_sha,
    )
    if source is None:
        return None
    from_run_id, raw_checkpoints, require_tree_sha = source

    new_commands: list[CheckCommand] = []
    resumed_lanes: dict[str, ResumedLanePlan] = {}
    for cmd in resolved_spec.commands:
        if cmd.name in cached_steps or not is_pytest_command(cmd):
            new_commands.append(cmd)
            continue
        validated = _validate_lane_checkpoint(
            cmd,
            raw_checkpoints.get(cmd.name),
            tree_shas=tree_shas,
            cas=db.cas,
            lane_env_keys=lane_env_keys,
            require_tree_sha=require_tree_sha,
        )
        if validated is None:
            new_commands.append(cmd)
            continue
        ev_sha, completed, remaining, collected_count, completed_nodeids_count = validated
        rewritten = rewrite_command_for_targeted_nodeids(cmd, remaining, preserve_selectors=True)
        if rewritten is None:
            new_commands.append(cmd)
            continue
        resumed_lanes[cmd.name] = ResumedLanePlan(
            lane=cmd.name,
            from_run_id=from_run_id,
            prior_events_cas_sha256=ev_sha,
            completed_test_files=completed,
            remaining_test_files=remaining,
            original_cmd=cmd,
            rewritten_cmd=rewritten,
            collected_count=collected_count,
            completed_nodeids_count=completed_nodeids_count,
        )
        new_commands.append(rewritten)

    if not resumed_lanes:
        return None
    return CheckpointResumePlan(
        from_run_id=from_run_id,
        execution_spec=replace(resolved_spec, commands=tuple(new_commands)),
        resumed_lanes=resumed_lanes,
    )


def resumed_step_events_ok(step: StepResult) -> bool:
    if not isinstance(step.test_summary, dict):
        return True
    return (
        not step.test_summary.get("internal_error")
        and step.test_summary.get("capture_status") != "unknown"
        and int(step.test_summary.get("failed") or 0) == 0
        and int(step.test_summary.get("collect_errors") or 0) == 0
        and int(step.test_summary.get("worker_crashes") or 0) == 0
    )


def finalize_resumed_result(
    result: VerificationResult,
    resolved_spec: RunSpec,
    resume_plan: CheckpointResumePlan | None,
    *,
    cas: ContentStore,
    pin_digests: Callable[[list[str]], None] | None = None,
) -> tuple[VerificationResult, dict[str, dict[str, Any]], tuple[str, ...]]:
    """Verify resumed steps, restore canonical argv/digests, and build dual-segment provenance."""
    if resume_plan is None or not resume_plan.resumed_lanes:
        return result, {}, ()

    final_steps: list[StepResult] = []
    resumed_checkpoints: dict[str, dict[str, Any]] = {}
    extra_pins: list[str] = []
    any_forced_fail = False

    for step in result.steps:
        lp = resume_plan.resumed_lanes.get(step.name)
        if lp is None:
            final_steps.append(step)
            continue
        ev_ok = resumed_step_events_ok(step)
        if step.passed and ev_ok:
            final_steps.append(replace(step, argv=lp.original_cmd.argv))
            resumed_checkpoints[step.name] = {
                "from_run_id": lp.from_run_id,
                "prior_events_cas_sha256": lp.prior_events_cas_sha256,
                "resumed_events_cas_sha256": step.test_events_cas_sha256,
                "completed_test_files": list(lp.completed_test_files),
                "resumed_test_files": list(lp.remaining_test_files),
                "completed_test_files_count": len(lp.completed_test_files),
                "resumed_test_files_count": len(lp.remaining_test_files),
            }
            extra_pins.append(lp.prior_events_cas_sha256)
        else:
            if step.passed and not ev_ok:
                step = replace(step, exit_code=1)
                any_forced_fail = True
            final_steps.append(step)

    final_status = result.status
    final_error = result.error
    if any_forced_fail and final_status == "passed":
        final_status = "failed"
        final_error = (
            "; ".join(s.failure_summary() for s in final_steps if not s.passed) or "verification_failed"
        )

    if not resumed_checkpoints and not any_forced_fail:
        return result, {}, ()

    writer = cas.with_publication_pin(lambda d: pin_digests([d])) if pin_digests else cas
    ev_doc: dict[str, Any] = {
        "run_id": result.run_id,
        "plan": resolved_spec.to_dict(),
        "status": final_status,
        "error": final_error,
        "steps": [s.to_dict() for s in final_steps],
    }
    if resumed_checkpoints:
        ev_doc["resumed_checkpoints"] = resumed_checkpoints
    ev_ref = writer.put_json(ev_doc)
    updated = replace(
        result,
        status=final_status,
        error=final_error,
        steps=tuple(final_steps),
        evidence_cas_sha256=ev_ref.sha256,
        workspace_bytes_written=result.workspace_bytes_written + ev_ref.stored_bytes,
    )
    return updated, resumed_checkpoints, tuple(dict.fromkeys(extra_pins))
