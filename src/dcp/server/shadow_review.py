"""Schedule fingerprint-bound local observations independently of delivery workers."""
from __future__ import annotations

import logging
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor

_LOG = logging.getLogger(__name__)
_NAMESPACE = "local_shadow_pending"


class ShadowReviews:
    def __init__(self, db):
        self.db = db
        self._changed = threading.Condition()
        self._pool = None
        self._stop = threading.Event()
        self._jobs = {}
        self._cleanups = 0

    def submit(self, pid, fingerprint, cfg, observe):
        """Reserve the candidate across producers, including separate worker processes."""
        key = (pid, _NAMESPACE, fingerprint)
        queued = time.monotonic()
        stop = self._stop
        if stop.is_set():
            raise RuntimeError("shadow review executor is stopping")
        with self.db.write() as conn:
            now = time.time()
            if self.db.reusable_pre_land_report(conn, pid, fingerprint, now):
                return
            # Sweep abandoned reservations from a crashed producer.
            conn.execute("DELETE FROM kv_state WHERE project_id=? AND namespace=? "
                         "AND json_extract(value_inline, '$.expires') <= ?", (pid, _NAMESPACE, now))
            prior = self.db.kv_get_in_tx(conn, *key)
            if prior and prior[1]["expires"] > now:
                return
            reservation = {"owner": secrets.token_hex(16), "expires": now + cfg["queue_wait_timeout_seconds"]
                           + cfg.get("timeout_seconds", 300) + 60}
            self.db.kv_cas_put_in_tx(conn, *key, reservation)
        try:
            with self._changed:
                if stop.is_set():
                    raise RuntimeError("shadow review executor is stopping")
                if self._pool is None:
                    self._pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="dcp-shadow")
                future = self._pool.submit(self._run, key, reservation, observe, queued, stop)
                self._jobs[future] = (key, reservation)
                future.add_done_callback(self._finished)
        except BaseException:
            self._release([(key, reservation)])
            raise

    def _release(self, reservations):
        with self.db.write() as conn:
            for key, reservation in reservations:
                current = self.db.kv_get_in_tx(conn, *key)
                if current and current[1] == reservation:
                    conn.execute("DELETE FROM kv_state WHERE project_id=? AND namespace=? AND key=?", key)

    def _run(self, key, reservation, observe, queued, stop):
        try:
            if stop.is_set():
                return
            publish = observe(stop, queued)
            if publish:
                with self.db.write() as conn:
                    current = self.db.kv_get_in_tx(conn, *key)
                    if current and current[1] == reservation:
                        publish(conn)
        except Exception:
            _LOG.exception("local shadow observation failed for %s", key)
        finally:
            self._release([(key, reservation)])

    def start(self):
        with self._changed:
            if self._stop.is_set():
                self._stop = threading.Event()

    def _finished(self, future):
        if not future.cancelled():  # stop() releases reservations for cancelled jobs together.
            with self._changed:
                del self._jobs[future]
                self._changed.notify_all()

    def _release_cancelled(self, reservations):
        try:
            self._release(reservations)
        finally:
            with self._changed:
                self._cleanups -= 1
                self._changed.notify_all()

    def stop(self, timeout: float | None = None):
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._changed:
            self._stop.set()
            pool, self._pool = self._pool, None
            if pool is not None:
                pool.shutdown(wait=False, cancel_futures=True)
                cancelled = [f for f in self._jobs if f.cancelled()]
                if cancelled:
                    reservations = [self._jobs.pop(f) for f in cancelled]
                    self._cleanups += 1
                    # A running publisher can hold the SQLite writer beyond our shutdown budget.
                    threading.Thread(target=self._release_cancelled, args=(reservations,),
                                     name="dcp-shadow-cleanup", daemon=True).start()
            remaining = None if deadline is None else max(0, deadline - time.monotonic())
            self._changed.wait_for(lambda: not self._jobs and not self._cleanups, timeout=remaining)
