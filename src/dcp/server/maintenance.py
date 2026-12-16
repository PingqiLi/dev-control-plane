"""Independent, bounded storage maintenance and durable last-run receipts."""
from __future__ import annotations

import fcntl
import json
import logging
import time
from typing import Any

from ..core import NotFoundError, ValidationError
from ..core.db import DEFAULT_CAS_MAX_BYTES, PRE_LAND_QUEUE
from ..core.projects import is_patrol_enabled, project_repo_targets, resolve_git_backup_config
from ..pipeline import get_git_backup_status, replay_pending_github_closures, sync_issues_to_board
from ..pipeline.issue_sync import pending_issue_create_due, replay_pending_issue_creates, resolve_github_sync_policy
from ..pipeline.merge import prune_project_bare_repos
from ..pipeline.review_policy import pre_land_config
from .land_recovery import expire_operation_leases
from .services.acceptance_service import expire_pre_land_leases

_LOG = logging.getLogger(__name__)


def prune_staging(app):
    # Serialize observations across coordinators so a delayed scan cannot revive
    # a timestamp for an OID that disappeared and was later pushed again.
    with (app.db.path.parent / ".staging-maintenance.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _observe_and_prune(app)


def _observe_and_prune(app):
    db = app.db
    observed = {}
    with db.read() as conn:
        for repo, ref, oid, ts in conn.execute("SELECT * FROM staging_observations"):
            observed.setdefault(repo, {})[ref, oid] = ts
        protected = {r[0] for r in conn.execute(
            "SELECT source_commit FROM merge_intents WHERE state IN ('pending','uncertain') UNION "
            "SELECT commit_sha FROM verification_runs WHERE status='running' UNION "
            "SELECT commit_sha FROM pre_land_records WHERE status IN ('pending','claimed')")}
        for row in conn.execute("SELECT payload_inline,payload_cas_sha256 FROM operations WHERE "
                                "state IN ('queued','running','uncertain','cancel_requested')"):
            doc = db.unpack_json(*row)
            protected.update(value for key, value in db._json_reference_fields(doc)
                             if key in ("commit_sha", "source_commit", "head_sha"))
        for (digest,) in conn.execute(
            "SELECT p.sha256 FROM execution_attempts a JOIN cas_pins p ON p.owner_id=a.claim_token "
            "AND p.owner_type='attempt_snapshot' WHERE a.state IN ('running','uncertain')"
        ):
            protected.add(db.cas.get_json(digest).get("resolved_commit_sha"))
    before = {repo: dict(refs) for repo, refs in observed.items()}
    projects = app.projects.list()
    configured = {str(path.resolve()) for project in projects for path, _ in project_repo_targets(project) if path.is_dir()}
    summary = prune_project_bare_repos(projects, active_oids=protected, ref_observed_at_by_repo=observed)
    scanned = {r["repo"] for r in summary["reports"] if not r["skipped"]}
    with db.write() as conn:
        for repo in before.keys() - configured:
            conn.execute("DELETE FROM staging_observations WHERE repo=?", (repo,))
        for repo in scanned:
            old = before.get(repo, {})
            new = observed[repo]
            conn.executemany("DELETE FROM staging_observations WHERE repo=? AND ref=? AND oid=?",
                             ((repo, ref, oid) for ref, oid in old.keys() - new.keys()))
            conn.executemany("INSERT INTO staging_observations VALUES(?,?,?,?)",
                             ((repo, ref, oid, new[ref, oid]) for ref, oid in new.keys() - old.keys()))
    if summary.get("errors"):
        raise RuntimeError("; ".join(summary["errors"]))
    return summary


def run_storage_maintenance(pool):
    app = pool.app
    jobs = {
        "terminal": lambda: app.db.prune_terminal(sweep_cas=False),
        "cas_gc": lambda: app.db.cas.sweep(pinned_provider=app.db.active_cas_digests,
                                           max_age_seconds=14 * 86400, max_total_bytes=DEFAULT_CAS_MAX_BYTES),
        "workspaces": app.workspaces.cleanup_stale_runs,
        "mirrors": lambda: app.workspaces.gc_mirrors(strict=True),
        "shared_caches": app.workspaces.evict_shared_caches,
        "staging_refs": pool._prune_project_bare_repos,
        "wal": lambda: app.db.checkpoint(reclaim=True),
    }
    if app.capacity_gate:
        jobs["capacity"] = app.capacity_gate.prune_released_leases
    for name, action in jobs.items():
        if pool._stop.is_set():
            break
        start = time.monotonic()
        try:
            result = action()
            if name == "staging_refs":
                result = {k: result[k] for k in ("refs_deleted", "repos_scanned", "gc_runs")}
            update = {"last_success_at": time.time(), "error": None, "result": result}
        except Exception as exc:
            _LOG.exception("storage maintenance failed: %s", name)
            update = {"last_failure_at": time.time(), "error": str(exc)[:1000]}
        update["duration_seconds"] = time.monotonic() - start
        try:
            key = "maintenance." + name
            with app.db.write() as conn:
                row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
                receipt = json.loads(row[0]) if row else {}
                receipt.update(update)
                conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, json.dumps(receipt)))
        except Exception:
            _LOG.exception("could not record storage maintenance: %s", name)


class WorkerMaintenance:
    """Periodic scheduling, synchronization and retention phases of a worker pool."""

    def _expire_worker_leases(self) -> None:
        expired = expire_operation_leases(self.app)
        if expired:
            self.stats.inc("leases_expired", len(expired))

        # Shadow jobs have no delivery waiter to recover their lease. Probe the
        # lease index per project and take a writer only for projects with due work.
        now = time.time()
        db = self.app.db
        with db.read() as conn:
            projects = conn.execute(
                "SELECT project_id FROM projects p WHERE EXISTS (SELECT 1 FROM pre_land_records r "
                "WHERE r.project_id=p.project_id AND r.namespace=? AND r.status='claimed' AND r.lease_until<=?)",
                (PRE_LAND_QUEUE, now),
            ).fetchall()
        for (pid,) in projects:
            with db.write() as conn:
                spec = self.app.projects.get(pid, conn=conn).spec
                expire_pre_land_leases(db, conn, spec, pre_land_config(spec), time.time())

    def _maintain_operator_notifications(self) -> None:
        """Recover expired notification leases."""
        try:
            self.app.notifications.recover_expired_leases()
        except Exception:
            _LOG.warning("failed to recover expired operator notification leases", exc_info=True)
            return

    def _coordinator_tick(self) -> None:
        failed = False

        def run_phase(action, *args, **kwargs):
            nonlocal failed
            try:
                return action(*args, **kwargs)
            except Exception:
                failed = True
                _LOG.exception("Coordinator phase %s failed", getattr(action, "__name__", type(action).__name__))

        def patrol_enabled(pid):
            try:
                project = self.app.projects.get(pid)
            except (OSError, ValueError, TypeError, AttributeError, ValidationError) as exc:
                raise NotFoundError(f"cannot read scheduled project {pid}: {exc}") from exc
            return is_patrol_enabled(project.spec.config)

        now = time.monotonic()
        due = now - self._last_maint >= self.maintenance_tick_seconds
        if due:
            self._last_maint = now
            run_phase(self._expire_worker_leases)
            run_phase(self.app.inbox.expire_event_leases)
            expired_tasks = run_phase(self.app.tasks.expire_task_leases)
            if expired_tasks:
                self.stats.inc("task_leases_expired", len(expired_tasks))
            run_phase(self.app.tasks.unblock_due_tasks)
            run_phase(self._maintain_operator_notifications)

            def _is_idle_for_schedule(pid: str, sched_payload: dict[str, Any]) -> bool:
                check_global = bool(sched_payload.get("check_global_idle", True))
                if self.app.ops.has_active_work(None if check_global else pid):
                    return False
                min_idle = float(sched_payload.get("min_idle_seconds", 0.0))
                if min_idle > 0.0:
                    last_act = self.app.ops.last_activity_at(
                        None if check_global else pid, exclude_schedule=True
                    )
                    if last_act is not None and (time.time() - last_act) < min_idle:
                        return False
                return True

            run_phase(self.app.schedules.claim_due, is_idle=_is_idle_for_schedule)
            run_phase(self.app.schedules.dispatch_pending, self.app.ops, patrol_enabled=patrol_enabled)
            run_phase(self._maybe_trigger_github_sync, now)
            run_phase(self._maybe_trigger_git_backup, now)
        if now - self._last_prune >= self.prune_interval_seconds:
            self._last_prune = now
            run_phase(run_storage_maintenance, self)
            self.stats.inc("prune_runs")
        if due:
            self.app.metrics.maintenance("failed" if failed else "ok")

    def _prune_project_bare_repos(self) -> dict[str, Any]:
        summary = prune_staging(self.app)
        self.stats.inc("staging_refs_pruned", summary["refs_deleted"])
        return summary

    def _has_due_github_writeback(self, pid: str) -> bool:
        """Check committed pending creation and closure intents without contacting GitHub."""
        now_wall = time.time()
        try:
            tasks = self.app.tasks.list_tasks(pid)
        except Exception:
            return False
        for t in tasks:
            if pending_issue_create_due(t, now_wall):
                return True
            if t.state != "done":
                continue
            pending = t.context.get("github_pending_close")
            if not isinstance(pending, dict):
                continue
            if str(pending.get("state") or "") == "permanent_error":
                continue
            in_flight_until = pending.get("in_flight_until")
            if (
                pending.get("in_flight_token")
                and isinstance(in_flight_until, (int, float))
                and in_flight_until > now_wall
            ):
                continue
            next_at = pending.get("next_attempt_at")
            if isinstance(next_at, (int, float)) and next_at > now_wall:
                continue
            return True
        return False

    def _maybe_trigger_github_sync(self, now: float) -> None:
        """Non-blocking, ETag-cached, rate-limit-guarded periodic GitHub sync & pending-close replay."""
        try:
            projects = self.app.projects.list()
        except Exception:
            return
        for proj in projects:
            if proj.state != "active":
                continue
            try:
                policy = resolve_github_sync_policy(proj.spec)
            except ValidationError as exc:
                _LOG.warning("Skipping GitHub sync for %s: %s", proj.spec.project_id, exc)
                continue
            if not policy["enabled"]:
                continue
            pid = proj.spec.project_id
            want_pull = bool(policy["auto_pull"])
            replay_only = False
            explicit_auto = policy["explicit_auto_sync"]
            explicit_interval = policy["explicit_poll_interval"]
            if not want_pull:
                # Local-First projects without explicit `auto_sync=true` never run implicit background pull,
                # while still compensating committed `github_pending_close` intents when sync is enabled.
                if not self._has_due_github_writeback(pid):
                    continue
                if not self.app.github.has_credentials():
                    continue
                replay_only = True
            elif explicit_auto is not True and explicit_interval is None and not self.app.github.has_credentials():
                continue

            interval = float(policy["poll_interval_seconds"])
            if not replay_only and interval <= 0:
                continue
            effective_interval = (
                min(interval, 60.0) if (replay_only and interval > 0) else (60.0 if replay_only else interval)
            )
            min_rem = int(policy["min_rate_limit_remaining"])
            with self._sync_lock:
                if pid in self._github_sync_in_flight:
                    continue
                last = self._last_github_sync.get(pid)
                if last is None:
                    if not replay_only and now - self._started_at < 2.0 and explicit_interval is None:
                        continue
                elif now - last < effective_interval:
                    continue
                if not self.app.github.can_background_poll(min_remaining=min_rem):
                    self._last_github_sync[pid] = now
                    self.app.record_github_sync_status(
                        pid,
                        {
                            "ok": False,
                            "synced_at": time.time(),
                            "not_modified": False,
                            "rate_limit": self.app.github.rate_limit_snapshot(),
                            "error": f"rate_limit_guard: remaining < {min_rem}; deferred until reset",
                        },
                    )
                    continue
                self._github_sync_in_flight.add(pid)
                self._last_github_sync[pid] = now

            def _run_sync(
                target_pid: str = pid, is_replay_only: bool = replay_only, reserve: int = min_rem,
            ) -> None:
                try:
                    if is_replay_only:
                        replay_pending_github_closures(
                            self.app.projects,
                            self.app.tasks,
                            self.app.github,
                            target_pid,
                        )
                    else:
                        report = sync_issues_to_board(
                            self.app.projects,
                            self.app.tasks,
                            self.app.github,
                            target_pid,
                            state="open", plugins=self.app.plugins,
                        )
                        self.app.record_github_sync_status(
                            target_pid,
                            {
                                "ok": True,
                                "synced_at": report.get("synced_at"),
                                "fetched": report.get("fetched", 0),
                                "not_modified": bool(report.get("not_modified", False)),
                                "rate_limit": report.get("rate_limit") or self.app.github.rate_limit_snapshot(),
                                "error": None,
                            },
                        )
                    replay_pending_issue_creates(
                        self.app.projects, self.app.tasks, self.app.github, target_pid, min_remaining=reserve
                    )
                except Exception as exc:
                    _LOG.warning("background github sync failed for %s: %s", target_pid, exc)
                    if not is_replay_only:
                        self.app.record_github_sync_status(
                            target_pid,
                            {
                                "ok": False,
                                "synced_at": time.time(),
                                "not_modified": False,
                                "rate_limit": self.app.github.rate_limit_snapshot(),
                                "error": str(exc)[:240],
                            },
                        )
                finally:
                    with self._sync_lock:
                        self._github_sync_in_flight.discard(target_pid)

            try:
                started = self.app.lifecycle.start_background(f"gh-sync-{pid[:12]}", _run_sync)
            except RuntimeError:
                _LOG.warning("Could not start background github sync for %s", pid, exc_info=True)
                started = False
            if not started:
                with self._sync_lock:
                    self._github_sync_in_flight.discard(pid)

    def _maybe_trigger_git_backup(self, now: float) -> None:
        """Non-blocking periodic canonical->remote backup sync and failed-push retry loop."""
        try:
            projects = self.app.projects.list()
        except Exception:
            return
        now_wall = time.time()
        for proj in projects:
            if proj.state != "active":
                continue
            cfg = resolve_git_backup_config(proj.spec)
            if not cfg["enabled"]:
                continue
            pid = proj.spec.project_id
            interval = int(cfg["interval_seconds"])
            backoff = int(cfg["retry_backoff_seconds"])
            try:
                status = get_git_backup_status(self.app.db, proj.spec)
            except Exception:
                _LOG.warning("failed to inspect git_backup status for %s", pid, exc_info=True)
                continue

            live_head = status.get("local_head_sha")
            last_pushed = status.get("last_pushed_sha")
            last_attempt = status.get("last_attempt_at")
            failures = int(status.get("consecutive_failures") or 0)

            need_catchup = bool(live_head and last_pushed != live_head)
            periodic_due = bool(
                interval > 0
                and (
                    last_attempt is None
                    or (now_wall - float(last_attempt)) >= float(interval)
                )
            )
            if not need_catchup and not periodic_due:
                continue

            if last_attempt is not None:
                elapsed = now_wall - float(last_attempt)
                if failures > 0:
                    cap = max(float(interval) if interval > 0 else float(backoff), float(backoff))
                    wait_sec = min(float(backoff) * (2 ** min(failures - 1, 6)), cap)
                    if elapsed < wait_sec:
                        continue
                elif need_catchup and elapsed < float(backoff) and not periodic_due:
                    continue

            with self._sync_lock:
                last_mono = self._last_git_backup_trigger.get(pid)
                if last_mono is not None and (now - last_mono) < min(float(backoff), 10.0):
                    continue
                self._last_git_backup_trigger[pid] = now

            self.app.trigger_git_backup_async(
                pid,
                reason="periodic" if (periodic_due and not need_catchup) else "catchup",
                force_check=periodic_due,
            )

    def _maintenance_loop(self):
        while not self._stop.is_set():
            try:
                self._coordinator_tick()
            except Exception:
                self.app.metrics.maintenance("failed")
                _LOG.exception("maintenance tick failed")
            self._stop.wait(max(0.01, min(self.maintenance_tick_seconds, self.prune_interval_seconds)))
