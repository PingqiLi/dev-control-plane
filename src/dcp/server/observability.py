"""Process-local admission counters and correlation fields for access and execution logs."""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import replace

from ..core.correlation import request_id
from ..core.db import is_sqlite_lock_error
from .responses import HttpResponse

_LOG = logging.getLogger("dcp.server.http")


class RuntimeMetrics:
    def __init__(self, db):
        self.db = db
        self._lock = threading.Lock()
        self._values = {"http_connection_rejections": 0, "db_busy_count": 0,
                        "last_maintenance_tick_at": None, "last_maintenance_tick_status": None}

    def increment(self, name):
        with self._lock:
            self._values[name] += 1

    def maintenance(self, status):
        tick = {"last_maintenance_tick_at": time.time(), "last_maintenance_tick_status": status}
        with self._lock:
            self._values.update(tick)
        try:
            with self.db.write() as conn:
                conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('maintenance.coordinator',?)",
                             (json.dumps(tick),))
        except sqlite3.Error:
            _LOG.warning("could not publish maintenance tick", exc_info=True)

    def snapshot(self):
        # Standalone workers publish here too, even when the HTTP server runs with --workers 0.
        with self.db.read() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key='maintenance.coordinator'").fetchone()
        with self._lock:
            values = dict(self._values)
        if row:
            tick = json.loads(row[0])
            if tick["last_maintenance_tick_at"] >= (values["last_maintenance_tick_at"] or 0):
                values.update(tick)
        return values


def dispatch_observed(action, method, headers, metrics, *, logger=None):
    logger = logger or _LOG
    supplied = headers.get("x-request-id", "")
    rid = supplied if re.fullmatch(r"[A-Za-z0-9._-]{1,128}", supplied) else uuid.uuid4().hex
    token = request_id.set(rid)
    started = time.monotonic()
    fields = {"method": method, "route": "unmatched", "request_id": rid}
    try:
        try:
            response = action(fields)
        except Exception as exc:
            if is_sqlite_lock_error(exc):
                metrics.increment("db_busy_count")
                response = HttpResponse(503, {"error": "database_busy", "message": "database temporarily busy; retry shortly"},
                                        headers={"Retry-After": "2"})
            else:
                response = HttpResponse(500, {"error": "internal_error", "message": type(exc).__name__})
                error_fields = {**fields, "status": 500, "duration_ms": round(1000 * (time.monotonic() - started), 3)}
                logger.exception(json.dumps(error_fields, sort_keys=True), extra=error_fields)
        fields.update(status=response.status, duration_ms=round(1000 * (time.monotonic() - started), 3))
        logger.log(logging.WARNING if response.status >= 500 else logging.INFO,
                   json.dumps(fields, sort_keys=True), extra=fields)
        return replace(response, headers={**response.headers, "X-Request-ID": rid})
    finally:
        request_id.reset(token)
