"""Authoritative CI history and durable lane evidence."""
from dataclasses import replace
import time

from ..core.contracts import StepResult
from ..core.db import LANE_CACHE_TTL_SECONDS
from ..core.errors import ValidationError
from ..core.schema import DEFAULT_JSON_MAX_BYTES, canonical_text, loads_strict_json
from ..core.test_failures import extract_task_id
from ..core.test_timings import LaneHint
from .checkpoint_resume import (
    ELASTIC_WITHDRAW_ERROR, _unpack_unblocked_summary, failed_before_interrupt, resumed_step_events_ok,
)
from .verification_summary import unpack_summary


def previous_targeted_lanes(db, project_id, aggregate_key) -> tuple[LaneHint, ...]:
    """Retain the last task candidate's layout across revisions, including failed CI."""
    if not extract_task_id(aggregate_key):
        return ()
    with db.read() as conn:
        # A new task has no matches. Avoid walking the whole project's creation index.
        row = conn.execute(
            "SELECT summary_json, evidence_cas_sha256 FROM verification_runs INDEXED BY idx_vruns_lookup "
            "WHERE project_id=? AND aggregate_key=? AND status IN ('passed','failed') "
            "AND json_valid(summary_json) AND coalesce(json_extract(summary_json, '$.mode'),'targeted')='targeted' "
            "AND json_extract(summary_json, '$.integration_tree_sha') IS NULL "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1", (project_id, aggregate_key),
        ).fetchone()
    if row is None:
        return ()
    try:
        summary = unpack_summary(row["summary_json"], db.cas)
        steps = [StepResult.from_dict(s) for s in summary["steps"]]
        hints = [LaneHint(s.name, s.argv, s.passed) for s in steps]
    except Exception:
        return ()  # Pruned or unreadable history must not block fresh planning.
    skipped = summary.get("skipped_lanes")
    if skipped and row["evidence_cas_sha256"]:
        try:
            plan = db.cas.get_json(row["evidence_cas_sha256"])["plan"]
            hints.extend(LaneHint(str(c["name"]), tuple(map(str, c["argv"])), False)
                         for c in plan["commands"] if c["name"] in skipped)
        except Exception:
            pass  # The executed lanes are still useful without the full plan.
    return tuple(hints)


def ci_rows(conn, project_id, *, commit_sha, plan_digest=None, aggregate_key=None, limit=1):
    # Admission order wins even if a superseded worker finishes late. Filter
    # partial runs before LIMIT and retain legacy rows that predate modes.
    return conn.execute(
        "SELECT * FROM verification_runs WHERE project_id=? AND commit_sha=? "
        "AND (? IS NULL OR aggregate_key=?) "
        "AND (? IS NULL OR json_extract(summary_json, '$.plan_digest')=?) "
        "AND coalesce(json_extract(summary_json, '$.mode'), '') NOT IN ('precheck', 'targeted_rerun') "
        "ORDER BY created_at DESC, rowid DESC LIMIT ?",
        (project_id, commit_sha, aggregate_key, aggregate_key, plan_digest, plan_digest, limit),
    )


def clean_interruption(row, cas):
    if row["status"] != "failed":
        return False
    try:
        hot = loads_strict_json(row["summary_json"])
        if hot.get("lane_reuse_blocked"):
            return False
        summary = unpack_summary(row["summary_json"], cas) if "summary_parts" in hot else hot
        return (
            summary.get("reconciled_at") is not None
            and summary.get("error") in ("interrupted_by_restart", "interrupted_stale_run", ELASTIC_WITHDRAW_ERROR)
            and not summary.get("lane_reuse_blocked")
            and not summary.get("cancelled")
            and isinstance(summary.get("steps"), list)
            and all(StepResult.from_dict(step).passed for step in summary["steps"])
        )
    except Exception:
        # Missing or malformed evidence cannot establish a clean interruption.
        return False


def retry_sources(row, cas):
    """Only the latest completed attempt can attest to a passing sibling on retry."""
    if row["status"] != "failed":
        return False
    try:
        summary = _unpack_unblocked_summary(row["summary_json"], cas)
        if (not summary or not summary.get("retry_passed_lanes")
                or summary.get("reconciled_at") is not None or summary.get("cancelled")
                or summary.get("error") == "cancelled_by_request"):
            return False
        steps = [StepResult.from_dict(raw) for raw in summary["steps"]]
        if not any(not s.passed and not s.cancelled for s in steps):
            return False
        return {
            s.name: s.reused_from_run_id if s.cached else row["run_id"]
            for s in steps if s.passed and not s.stop_reason
        }
    except Exception:
        return False


def lookup_lane_cache(verifier, conn, spec, run_spec, tree_shas, run_id, now, *, exact_commit_only=False, sources=True):
    hits = {}
    for cmd in run_spec.commands:
        tsha = tree_shas.get(cmd.name)
        if not tsha:
            continue
        row = conn.execute(
            "SELECT run_id, commit_sha, result_json FROM lane_cache WHERE project_id = ? AND lane_name = ? "
            "AND tree_sha = ? AND env_key = ? AND cmd_digest = ? AND created_at >= ?",
            (*verifier._lane_key(spec, run_spec, cmd, tsha), now - LANE_CACHE_TTL_SECONDS),
        ).fetchone()
        if row is None or (exact_commit_only and row["commit_sha"] != run_spec.commit_sha):
            continue
        if sources is not True and (not sources or sources.get(cmd.name) != row["run_id"]):
            continue
        try:
            step = StepResult.from_dict(loads_strict_json(row["result_json"]))
        except (ValidationError, ValueError, TypeError, KeyError, OverflowError):
            continue
        if not step.passed or step.stop_reason or step.name != cmd.name or step.argv != cmd.argv:
            continue
        logs = [step.stdout_cas_sha256, step.stderr_cas_sha256, step.test_events_cas_sha256]
        if any(digest and not verifier.db.cas.exists(digest) for digest in logs):
            continue
        if run_id is None:
            # Probe only. The incremental executor rechecks and pins the hit at admission.
            return True
        hits[cmd.name] = replace(
            step, cached=True, duration_seconds=0.0, queue_wait_seconds=0.0, tree_sha=tsha,
            reused_from_run_id=row["run_id"], reuse_reason="lane_cache",
            tail_excerpt=f"[cached lane hit tree={tsha[:12]}]",
        )
        verifier.db.pin_cas(conn, "verification_attempt", f"{spec.project_id}:{run_id}", logs, now=now)
    return hits


def resolve_preverified_steps(resolved_spec, preverified_steps, *, cached_steps, cas, pin_digests):
    """Admit candidate evidence only for matching integration commands with live logs."""
    for cmd in resolved_spec.commands:
        if cmd.name in cached_steps or cmd.name not in preverified_steps:
            continue
        step, expected_digest, source_run_id = preverified_steps[cmd.name]
        if not step.passed or cmd.cmd_digest != expected_digest:
            continue
        refs = [ref for ref in (step.stdout_cas_sha256, step.stderr_cas_sha256, step.test_events_cas_sha256)
                if ref is not None]
        if not all(cas.exists(ref) for ref in refs):
            continue
        if refs:
            pin_digests(refs)
        cached_steps[cmd.name] = replace(
            step, cached=True, duration_seconds=0.0, queue_wait_seconds=0.0,
            reused_from_run_id=source_run_id, reuse_reason="disjoint_merge",
            tail_excerpt=f"[disjoint merge from {source_run_id}]",
        )


def record_lane(conn, key, run_id, commit_sha, step, now):
    if step is not None and step.cached:
        return
    raw = canonical_text(step.to_dict()) if step and step.passed and not step.stop_reason else None
    if not raw or len(raw) > DEFAULT_JSON_MAX_BYTES:
        conn.execute(
            "DELETE FROM lane_cache WHERE project_id=? AND lane_name=? AND tree_sha=? "
            "AND env_key=? AND cmd_digest=?", key,
        )
    else:
        # snapshot_roots scans lane_cache.result_json for all three log digests.
        # This row pins them independently of the attempt until replacement or expiry.
        conn.execute(
            "INSERT OR REPLACE INTO lane_cache("
            "project_id, lane_name, tree_sha, env_key, cmd_digest, run_id, "
            "commit_sha, result_json, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (*key, run_id, commit_sha, raw, now),
        )


def build_lane_callback(db, *, spec, plan, digest, run_id, tree_shas, lane_key_fn, now,
                        resume_plan=None, maintenance_requeue=None):
    commands = {cmd.name: cmd for cmd in plan.commands}
    resumed_lanes = resume_plan.resumed_lanes if resume_plan is not None else {}

    def completed(step: StepResult) -> None:
        if step.cached:
            return
        # Maintenance stops a lane without invalidating the work already done.
        # The settlement transaction still checks the durable user cancellation.
        if step.cancelled and maintenance_requeue and maintenance_requeue() and not failed_before_interrupt(step):
            return
        if lp := resumed_lanes.get(step.name):
            if step.passed and resumed_step_events_ok(step):
                step = replace(step, argv=lp.original_cmd.argv)
            elif step.passed:
                step = replace(step, exit_code=1)
        tree = tree_shas.get(step.name)
        if step.passed and not tree:
            return
        with db.write() as conn:
            if not step.passed:
                # A crash during another lane must not erase a known failure,
                # even for commands without declared inputs or a forced run.
                conn.execute(
                    "UPDATE verification_runs SET summary_json=json_set(summary_json,'$.lane_reuse_blocked',1) "
                    "WHERE project_id=? AND run_id=? AND status='running'", (spec.project_id, run_id),
                )
            if not tree:
                return
            latest = ci_rows(conn, spec.project_id, commit_sha=plan.commit_sha, plan_digest=digest).fetchone()
            if not latest or latest["run_id"] != run_id or latest["status"] != "running":
                return
            key = lane_key_fn(spec, plan, commands[step.name], tree)
            record_lane(conn, key, run_id, plan.commit_sha, step, time.time() if now is None else now)

    return completed
