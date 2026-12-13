"""Project-scoped, at-most-once headless dispatches with cold prompt and result bodies."""

from __future__ import annotations

from contextlib import contextmanager
import json
import re
import time
import uuid

from .db import StateDB
from .errors import ConflictError, NotFoundError, StaleClaimError
from .harness_policy import NAME, PERMISSIONS
from .schema import canonical_text, check_finite_number, check_positive_int, check_text, require, sha256_bytes

TERMINAL_STATES = ("succeeded", "failed", "cancelled", "uncertain")
RETENTION_SECONDS = 7 * 86400
EXCERPT_CHARS = 512
MAX_BATCH = 64
DEFAULT_TIMEOUT = 600

_SCHEMA = """
CREATE TABLE IF NOT EXISTS subagent_dispatches (
    project_id TEXT NOT NULL, dispatch_id TEXT NOT NULL,
    target_harness TEXT NOT NULL, target_model TEXT, target_host_id TEXT, workdir TEXT NOT NULL,
    requested_permission TEXT NOT NULL, clamp_permission INTEGER NOT NULL, timeout_sec REAL NOT NULL,
    from_harness TEXT, from_thread TEXT, from_task_id TEXT,
    state TEXT NOT NULL, worker_host_id TEXT, worker_id TEXT, claim_token TEXT, lease_until REAL,
    effective_permission TEXT, exit_code INTEGER, elapsed_s REAL, session_id TEXT, ok INTEGER, error TEXT,
    permission_decisions_json TEXT,
    prompt_cas_sha256 TEXT NOT NULL, prompt_excerpt TEXT NOT NULL, output_cas_sha256 TEXT, output_excerpt TEXT,
    created_at REAL NOT NULL, updated_at REAL NOT NULL, expires_at REAL NOT NULL,
    PRIMARY KEY(project_id, dispatch_id)
)
"""
_BY_ID = "SELECT * FROM subagent_dispatches WHERE project_id=? AND dispatch_id=?"


def _clock(now):
    return time.time() if now is None else check_finite_number(now, "now")


def _view(row, *, claimed=False):
    data = dict(row)
    if not claimed:
        data.pop("claim_token")
    data["clamp_permission"] = bool(data["clamp_permission"])
    if data["ok"] is not None:
        data["ok"] = bool(data["ok"])
    data["permission_decisions"] = json.loads(data.pop("permission_decisions_json") or "[]")
    data["output"] = data["output_excerpt"]
    return data


def _expire(conn, ts, projects=None, *, limit=None):
    scope = "" if projects is None else " AND project_id IN (SELECT value FROM json_each(?))"
    params = () if projects is None else (canonical_text(list(projects)),)
    if limit is not None:
        scope += " LIMIT ?"
        params = (*params, limit)
    # A missing worker may already have made changes. Never return a lease to the queue.
    conn.execute(
        "UPDATE subagent_dispatches SET state='uncertain', error='worker_lease_expired', ok=0, "
        "claim_token=NULL, lease_until=NULL, updated_at=?, expires_at=? "
        "WHERE rowid IN (SELECT rowid FROM subagent_dispatches WHERE state='running' AND lease_until<=?"
        + scope + ")", (ts, ts + RETENTION_SECONDS, ts, *params))
    conn.execute(
        "UPDATE subagent_dispatches SET state='cancelled', error='queue_expired', ok=0, updated_at=?, expires_at=? "
        "WHERE rowid IN (SELECT rowid FROM subagent_dispatches WHERE state='queued' AND expires_at<=?"
        + scope + ")", (ts, ts + RETENTION_SECONDS, ts, *params))


def prune_dispatches(conn, current, limit):
    _expire(conn, current, limit=limit)
    expired = conn.execute(
        "SELECT project_id,dispatch_id FROM subagent_dispatches WHERE expires_at<=? "
        "AND state IN ('succeeded','failed','cancelled','uncertain') LIMIT ?", (current, limit)).fetchall()
    conn.executemany("DELETE FROM cas_pins WHERE owner_type='subagent_dispatch' AND owner_id=?",
                     ((f"{pid}:{did}",) for pid, did in expired))
    conn.executemany("DELETE FROM subagent_dispatches WHERE project_id=? AND dispatch_id=?", expired)
    return len(expired)


class DispatchQueueStore:
    def __init__(self, db: StateDB):
        self.db = db
        with db.read() as conn:
            if conn.execute("SELECT 1 FROM sqlite_schema WHERE name='subagent_dispatches'").fetchone():
                return
        with db.write() as conn:
            conn.execute(_SCHEMA)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_dispatch_queue ON subagent_dispatches"
                         "(project_id,state,target_harness,created_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_dispatch_lease ON subagent_dispatches"
                         "(lease_until) WHERE state='running'")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_dispatch_expiry ON subagent_dispatches(expires_at)")

    @contextmanager
    def _payload_write(self, text):
        """Publish outside the row transaction, keeping a temporary GC root until transfer."""
        if text is None:
            with self.db.write() as conn:
                yield conn, None
            return
        owner = uuid.uuid4().hex
        with self.db.publication_scope(owner) as writer:
            digest = writer.put_bytes(text.encode("utf-8"), media_type="text/plain").sha256
            with self.db.write() as conn:
                self.db.transfer_publication(conn, owner, [digest])
                yield conn, digest

    def enqueue_dispatch(self, project_id, *, target_harness, prompt, workdir, target_model=None,
                         target_host_id=None, requested_permission="readonly", clamp_permission=False,
                         timeout_sec=DEFAULT_TIMEOUT, from_harness=None, from_thread=None, from_task_id=None,
                         dispatch_id=None, idempotency_key=None, now=None):
        if idempotency_key is not None:
            require(dispatch_id is None or dispatch_id == idempotency_key, "conflicting dispatch IDs")
            dispatch_id = idempotency_key
        did = uuid.uuid4().hex if dispatch_id is None else check_text(dispatch_id, "dispatch_id", max_len=128)
        require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]*", did), "invalid dispatch_id")
        require(NAME.fullmatch(check_text(target_harness, "target_harness")), "invalid target_harness")
        check_text(workdir, "workdir", max_len=4096)
        require(isinstance(prompt, str) and prompt.strip() and "\0" not in prompt, "invalid prompt")
        if requested_permission == "workspace_write":
            requested_permission = "workspace_dev"
        require(requested_permission in PERMISSIONS, "invalid requested_permission")
        require(type(clamp_permission) is bool, "clamp_permission must be boolean")
        timeout = check_finite_number(timeout_sec, "timeout_sec")
        require(0 < timeout <= 86400, "timeout_sec must be positive and at most 86400")
        fields = dict(target_model=target_model, target_host_id=target_host_id, from_harness=from_harness,
                      from_thread=from_thread, from_task_id=from_task_id)
        for key, value in fields.items():
            if value is not None:
                check_text(value, key)
        require(not target_model or not target_model.startswith("-"), "invalid target_model")
        fields.update(target_harness=target_harness, workdir=workdir, requested_permission=requested_permission,
                      clamp_permission=clamp_permission, timeout_sec=timeout)
        # A replay should neither publish new content nor extend an expired lease.
        if dispatch_id is not None:
            try:
                existing = self.get_dispatch(project_id, did, now=now)
            except NotFoundError:
                pass
            else:
                fields["prompt_cas_sha256"] = sha256_bytes(prompt.encode("utf-8"))
                return self._replay(existing, fields)
        with self._payload_write(prompt) as (conn, digest):
            ts = _clock(now)
            fields["prompt_cas_sha256"] = digest
            existing = conn.execute(_BY_ID, (project_id, did)).fetchone()
            if existing:
                return self._replay(_view(existing), fields)
            row = conn.execute(
                "INSERT INTO subagent_dispatches(project_id,dispatch_id,target_harness,target_model,target_host_id,"
                "workdir,requested_permission,clamp_permission,timeout_sec,from_harness,from_thread,from_task_id,"
                "prompt_cas_sha256,prompt_excerpt,state,created_at,updated_at,expires_at) VALUES "
                "(:pid,:did,:target_harness,:target_model,:target_host_id,:workdir,:requested_permission,"
                ":clamp_permission,:timeout_sec,:from_harness,:from_thread,:from_task_id,:prompt_cas_sha256,"
                ":excerpt,'queued',:ts,:ts,:expires) RETURNING *",
                dict(fields, pid=project_id, did=did, excerpt=prompt[:EXCERPT_CHARS], ts=ts, expires=ts+RETENTION_SECONDS)
            ).fetchone()
            self.db.pin_cas(conn, "subagent_dispatch", f"{project_id}:{did}", [digest])
            return _view(row)

    @staticmethod
    def _replay(item, fields):
        if any(item[k] != v for k, v in fields.items()):
            raise ConflictError("dispatch_id already used with a different request")
        return dict(item, idempotent_replay=True)

    def get_dispatch(self, project_id, dispatch_id, *, include_output=False, now=None):
        key = (project_id, dispatch_id)
        with self.db.read() as conn:
            row = conn.execute(_BY_ID, key).fetchone()
        if row is None:
            raise NotFoundError(f"dispatch not found: {dispatch_id}")
        ts = _clock(now)
        if ((row["state"] == "running" and row["lease_until"] <= ts) or
                (row["state"] == "queued" and row["expires_at"] <= ts)):
            with self.db.write() as conn:
                _expire(conn, ts, [project_id])
                row = conn.execute(_BY_ID, key).fetchone()
        item = _view(row)
        if include_output and item["output_cas_sha256"]:
            item["output"] = self.db.cas.get_bytes(item["output_cas_sha256"]).decode("utf-8")
        return item

    def list_dispatches(self, project_id, *, state=None, from_task_id=None, limit=50, now=None):
        check_positive_int(limit, "limit", maximum=500)
        require(state is None or state in ("queued", "running", *TERMINAL_STATES), "invalid state")
        with self.db.write() as conn:
            _expire(conn, _clock(now), [project_id])
            rows = conn.execute(
                "SELECT * FROM subagent_dispatches WHERE project_id=? AND (? IS NULL OR state=?) "
                "AND (? IS NULL OR from_task_id=?) ORDER BY created_at DESC,rowid DESC LIMIT ?",
                (project_id, state, state, from_task_id, from_task_id, limit)).fetchall()
        return [_view(row) for row in rows]

    def claim_dispatches(self, project_ids, *, host_id, harnesses, worker_id, limit=1, lease_seconds=None, now=None):
        check_text(host_id, "host_id")
        check_text(worker_id, "worker_id")
        check_positive_int(limit, "limit", maximum=MAX_BATCH)
        if lease_seconds is not None:
            require(0 < check_finite_number(lease_seconds, "lease_seconds") <= 86500, "invalid lease_seconds")
        projects = list(project_ids)
        require(isinstance(harnesses, (list, tuple, set, frozenset)), "harnesses must be an array")
        names = [check_text(h, "harness") for h in harnesses]
        claimed = []
        with self.db.write() as conn:
            ts = _clock(now)
            _expire(conn, ts, projects)
            rows = conn.execute(
                "SELECT project_id,dispatch_id,timeout_sec FROM subagent_dispatches WHERE state='queued' "
                "AND project_id IN (SELECT value FROM json_each(?)) AND (target_host_id IS NULL OR target_host_id=?) "
                "AND target_harness IN (SELECT value FROM json_each(?)) ORDER BY created_at,rowid LIMIT ?",
                (canonical_text(projects), host_id, canonical_text(names), limit)).fetchall()
            for pid, did, timeout in rows:
                row = conn.execute(
                    "UPDATE subagent_dispatches SET state='running', worker_host_id=?, worker_id=?, "
                    "claim_token=?, lease_until=?, updated_at=? WHERE project_id=? AND dispatch_id=? RETURNING *",
                    (host_id, worker_id, uuid.uuid4().hex, ts + (lease_seconds or timeout + 60), ts, pid, did)
                ).fetchone()
                claimed.append(_view(row, claimed=True))
        for item in claimed:
            item["prompt"] = self.db.cas.get_bytes(item["prompt_cas_sha256"]).decode("utf-8")
        return claimed

    def complete_dispatch(self, project_id, dispatch_id, *, claim_token, state, ok=None, effective_permission=None,
                          exit_code=None, elapsed_s=None, session_id=None, output=None, error=None,
                          permission_decisions=None, now=None):
        check_text(claim_token, "claim_token")
        require(state in ("succeeded", "failed", "uncertain"), "invalid completion state")
        require(ok is None or (type(ok) is bool and ok == (state == "succeeded")), "ok and state disagree")
        require(effective_permission is None or effective_permission in PERMISSIONS, "invalid effective_permission")
        require(exit_code is None or type(exit_code) is int and -(2**63) <= exit_code < 2**63, "invalid exit_code")
        if elapsed_s is not None:
            require(check_finite_number(elapsed_s, "elapsed_s") >= 0, "negative elapsed_s")
        if session_id is not None:
            check_text(session_id, "session_id", max_len=512)
        require(output is None or isinstance(output, str), "output must be text")
        require(error is None or isinstance(error, str), "error must be text")
        require(permission_decisions is None or isinstance(permission_decisions, (list, dict)), "invalid decisions")
        decisions = canonical_text([] if permission_decisions is None else permission_decisions)
        require(len(decisions) <= 16384, "permission_decisions too large")
        # Reject unsolicited content before publication. The UPDATE below is the final fence.
        if output is not None:
            with self.db.read() as conn:
                active = conn.execute("SELECT 1 FROM subagent_dispatches WHERE project_id=? AND dispatch_id=? "
                                      "AND state='running' AND claim_token=?",
                                      (project_id, dispatch_id, claim_token)).fetchone()
            if not active:
                raise StaleClaimError("dispatch claim no longer active")
        with self._payload_write(output) as (conn, digest):
            ts = _clock(now)
            row = conn.execute(
                "UPDATE subagent_dispatches SET state=?, ok=?, effective_permission=?, exit_code=?, elapsed_s=?, "
                "session_id=?, output_cas_sha256=?, output_excerpt=?, error=?, permission_decisions_json=?, "
                "updated_at=?, expires_at=?, claim_token=NULL, lease_until=NULL "
                "WHERE project_id=? AND dispatch_id=? AND state='running' AND claim_token=? AND lease_until>? "
                "RETURNING *", (state, state == "succeeded", effective_permission, exit_code, elapsed_s, session_id,
                                digest, output and output[:EXCERPT_CHARS], error and error[:2048], decisions, ts,
                                ts + RETENTION_SECONDS, project_id, dispatch_id, claim_token, ts)).fetchone()
            if row is not None:
                self.db.pin_cas(conn, "subagent_dispatch", f"{project_id}:{dispatch_id}", [digest])
                return _view(row)
            _expire(conn, ts, [project_id])
        raise StaleClaimError("dispatch lease expired or claim token no longer active")
