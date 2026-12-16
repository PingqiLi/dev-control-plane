"""Local task monotonic numbering, atomic rekeying, and semantic ID migration."""

from __future__ import annotations

import re
import time
from collections.abc import Iterable
from typing import Any

from ..review_policy import review_post_land_cfg
from ..errors import ConflictError, NotFoundError, ValidationError
from ..schema import canonical_text, check_text, loads_strict_json
from .path_observations import discard_observations
from .models import (
    MAX_EXPLICIT_SEQ_JUMP,
    MAX_LOCAL_TASK_NUMBER,
    TASK_TEXT_SLOTS,
    _CANONICAL_LOCAL_TASK_ID_RE,
    _SEMANTIC_LOCAL_TASK_ID_RE,
    _is_github_task,
    has_active_delivery_fence,
    normalize_task_labels,
    parse_semantic_local_task_id,
    validate_task_id,
)


def _detach_paths(conn, project_id, clean_old, clean_new):
    # A renamed worktree binding must submit a new snapshot.
    discard_observations(conn, project_id, clean_old)
    discard_observations(conn, project_id, clean_new)
    # Preserve FK integrity on path_leases (no ON UPDATE CASCADE in schema):
    # snapshot + delete old leases, rekey tasks row, then re-insert leases under new_task_id.
    leases = conn.execute(
        "SELECT path_prefix, owner_thread, acquired_at FROM path_leases "
        "WHERE project_id = ? AND task_id = ? ORDER BY path_prefix ASC",
        (project_id, clean_old),
    ).fetchall()
    if leases:
        conn.execute(
            "DELETE FROM path_leases WHERE project_id = ? AND task_id = ?",
            (project_id, clean_old),
        )
    return leases


def _rewrite_consolidation_references(
    conn: Any, project_id: str, old_task_id: str, new_task_id: str, ts: float,
) -> list[str]:
    updated: list[str] = []
    rows = conn.execute(
        "SELECT task_id, blocked_reason, context_json FROM tasks WHERE project_id = ? AND task_id != ? "
        "AND (json_extract(context_json, '$.consolidated_into') = ? "
        "     OR json_extract(context_json, '$.consolidated_children') IS NOT NULL) "
        "ORDER BY task_id ASC",
        (project_id, new_task_id, old_task_id),
    ).fetchall()
    for row in rows:
        tctx = loads_strict_json(row["context_json"])
        changed = False
        new_blocked = row["blocked_reason"]
        if tctx.get("consolidated_into") == old_task_id:
            tctx["consolidated_into"] = new_task_id
            if new_blocked == f"consolidated_into:{old_task_id}":
                new_blocked = f"consolidated_into:{new_task_id}"
            changed = True
        children = tctx.get("consolidated_children")
        if isinstance(children, list):
            new_children = []
            children_changed = False
            for entry in children:
                if isinstance(entry, str) and entry == old_task_id:
                    new_children.append(new_task_id)
                    children_changed = True
                elif isinstance(entry, dict) and entry.get("task_id") == old_task_id:
                    new_children.append({**entry, "task_id": new_task_id})
                    children_changed = True
                else:
                    new_children.append(entry)
            if children_changed:
                tctx["consolidated_children"] = new_children
                changed = True
        if changed:
            tid = str(row["task_id"])
            conn.execute(
                "UPDATE tasks SET blocked_reason = ?, context_json = ?, updated_at = ? "
                "WHERE project_id = ? AND task_id = ?",
                (new_blocked, canonical_text(tctx), ts, project_id, tid),
            )
            updated.append(tid)
    return updated


class TaskMigrationMixin:
    """Mixin handling local task numbering and atomic rekeying."""

    db: Any

    @staticmethod
    def _set_local_seq_in_tx(conn: Any, project_id: str, seq: int, ts: float) -> None:
        val_txt = canonical_text({"last": int(seq)})
        row = conn.execute(
            "SELECT version FROM kv_state WHERE project_id = ? AND namespace = 'task_seq' AND key = 'local_number'",
            (project_id,),
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO kv_state(project_id, namespace, key, version, value_inline, value_cas_sha256, updated_at) "
                "VALUES (?, 'task_seq', 'local_number', 1, ?, NULL, ?)",
                (project_id, val_txt, ts),
            )
        else:
            conn.execute(
                "UPDATE kv_state SET version = version + 1, value_inline = ?, value_cas_sha256 = NULL, updated_at = ? "
                "WHERE project_id = ? AND namespace = 'task_seq' AND key = 'local_number'",
                (val_txt, ts, project_id),
            )

    @classmethod
    def _ensure_project_local_numbers_in_tx(cls, conn: Any, project_id: str, ts: float) -> int:
        """Idempotently initialize/backfill project-scoped monotonic local task numbers inside `conn`."""
        kv_row = conn.execute(
            "SELECT value_inline FROM kv_state WHERE project_id = ? AND namespace = 'task_seq' AND key = 'local_number'",
            (project_id,),
        ).fetchone()
        if kv_row is not None and kv_row["value_inline"]:
            parsed = loads_strict_json(kv_row["value_inline"])
            if isinstance(parsed, dict) and isinstance(parsed.get("last"), int):
                return int(parsed["last"])

        rows = conn.execute(
            "SELECT task_id, local_number, context_json, created_at FROM tasks "
            "WHERE project_id = ? ORDER BY created_at ASC, task_id ASC",
            (project_id,),
        ).fetchall()
        used: set[int] = set()
        pending_canonical: list[tuple[str, int, dict[str, Any]]] = []
        pending_hinted: list[tuple[str, int, dict[str, Any]]] = []
        pending_other: list[tuple[str, dict[str, Any]]] = []

        for r in rows:
            tid = str(r["task_id"])
            ctx = loads_strict_json(r["context_json"])
            col_num = r["local_number"]
            if isinstance(col_num, int) and 1 <= col_num <= MAX_LOCAL_TASK_NUMBER:
                used.add(col_num)
                if ctx.get("local_number") != col_num:
                    ctx["local_number"] = col_num
                    conn.execute(
                        "UPDATE tasks SET context_json = ? WHERE project_id = ? AND task_id = ?",
                        (canonical_text(ctx), project_id, tid),
                    )
                continue
            if _is_github_task(tid, ctx):
                continue
            m = _CANONICAL_LOCAL_TASK_ID_RE.fullmatch(tid)
            sem = parse_semantic_local_task_id(tid) if not m else None
            if m and 1 <= int(m.group(1)) <= MAX_LOCAL_TASK_NUMBER:
                pending_canonical.append((tid, int(m.group(1)), ctx))
            elif sem is not None:
                pending_canonical.append((tid, sem[1], ctx))
            else:
                ctx_num = ctx.get("local_number")
                if isinstance(ctx_num, int) and not isinstance(ctx_num, bool) and 1 <= ctx_num <= MAX_LOCAL_TASK_NUMBER:
                    pending_hinted.append((tid, ctx_num, ctx))
                else:
                    pending_other.append((tid, ctx))

        # Pass 1: Reserve canonical T-<N> primary keys first so legacy context hints never hijack them.
        for tid, req_num, ctx in pending_canonical:
            if req_num not in used:
                used.add(req_num)
                ctx["local_number"] = req_num
                conn.execute(
                    "UPDATE tasks SET local_number = ?, context_json = ? WHERE project_id = ? AND task_id = ?",
                    (req_num, canonical_text(ctx), project_id, tid),
                )
            else:
                pending_other.append((tid, ctx))

        # Pass 2: Honor non-conflicting legacy context.local_number hints.
        for tid, ctx_num, ctx in pending_hinted:
            if ctx_num not in used:
                used.add(ctx_num)
                ctx["local_number"] = ctx_num
                conn.execute(
                    "UPDATE tasks SET local_number = ?, context_json = ? WHERE project_id = ? AND task_id = ?",
                    (ctx_num, canonical_text(ctx), project_id, tid),
                )
            else:
                pending_other.append((tid, ctx))

        next_n = 1
        for tid, ctx in pending_other:
            while next_n in used:
                next_n += 1
            if next_n > MAX_LOCAL_TASK_NUMBER:
                raise ConflictError(f"local task number space exhausted for project {project_id}")
            used.add(next_n)
            ctx["local_number"] = next_n
            conn.execute(
                "UPDATE tasks SET local_number = ?, context_json = ? WHERE project_id = ? AND task_id = ?",
                (next_n, canonical_text(ctx), project_id, tid),
            )
            next_n += 1

        max_seq = max(used, default=0)
        cls._set_local_seq_in_tx(conn, project_id, max_seq, ts)
        return max_seq

    def ensure_local_numbers(self, project_id: str | None = None, *, now: float | None = None) -> dict[str, int]:
        """Idempotently backfill `local_number` for legacy local tasks across one or all projects."""
        ts = time.time() if now is None else now
        out: dict[str, int] = {}
        with self.db.write() as conn:
            if project_id:
                pids = [project_id]
            else:
                pids = [
                    str(r["project_id"])
                    for r in conn.execute("SELECT project_id FROM projects ORDER BY project_id ASC").fetchall()
                ]
            for pid in pids:
                out[pid] = self._ensure_project_local_numbers_in_tx(conn, pid, ts)
        return out

    @staticmethod
    def _split_reserves(conn: Any, project_id: str, task_id: str, number: int | None) -> bool:
        return conn.execute(
            "SELECT 1 FROM tasks WHERE project_id = ? AND "
            "(json_extract(context_json, '$.split_reserved_task_id') = ? OR "
            "json_extract(context_json, '$.pending_split_settlement.followup_local_number') = ? OR "
            "json_extract(context_json, '$.split_reserved_task_id') LIKE ?) LIMIT 1",
            (project_id, task_id, number, f"%-{number}" if number is not None else None),
        ).fetchone() is not None

    @classmethod
    def _allocate_next_local_number_in_tx(
        cls,
        conn: Any,
        project_id: str,
        cur_seq: int,
        ts: float,
        *,
        prefix: str | None = None,
    ) -> int:
        cand = 1 if cur_seq >= MAX_LOCAL_TASK_NUMBER - MAX_EXPLICIT_SEQ_JUMP else max(1, cur_seq + 1)
        aliases = conn.execute(
            "SELECT a.value FROM tasks t, json_each(t.context_json, '$.legacy_task_ids') a WHERE t.project_id = ?",
            (project_id,),
        )
        alias_numbers = {int(m[1]) for row in aliases if (m := re.search(r"-(\d+)$", str(row[0])))}
        while True:
            if cand > MAX_LOCAL_TASK_NUMBER:
                raise ConflictError(f"local task number space exhausted for project {project_id}")
            task_id = f"{prefix or 'T'}-{cand}"
            conflict = conn.execute(
                "SELECT 1 FROM tasks WHERE project_id = ? AND (local_number = ? OR task_id IN (?, ?)) LIMIT 1",
                (project_id, cand, f"T-{cand}", task_id),
            ).fetchone()
            if conflict is None and cand not in alias_numbers and not cls._split_reserves(conn, project_id, task_id, cand):
                cls._set_local_seq_in_tx(conn, project_id, cand, ts)
                return cand
            cand += 1

    def rekey_local_task(
        self,
        project_id: str,
        old_task_id: str,
        new_task_id: str,
        *,
        add_labels: Iterable[str] = (),
        actor: str = "local",
        reason: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Atomically rekey a local task ID inside one SQLite write transaction.

        Updates `tasks.task_id`, downstream `depends_on_json`, active `path_leases`,
        `audit_log.entity_id`, and `cas_pins`, appends `add_labels` and `legacy_task_ids`
        into `context_json`, and writes a `task.rekey` audit log record.
        """
        check_text(project_id, "project_id", allow_whitespace=False)
        clean_old = check_text(str(old_task_id or "").strip(), "old_task_id", allow_whitespace=False)
        clean_new = validate_task_id(str(new_task_id or "").strip(), "new_task_id")
        if clean_old == clean_new:
            raise ValidationError("new_task_id must differ from old_task_id")
        if re.fullmatch(r"gh-\d+", clean_new, re.IGNORECASE):
            raise ValidationError("task_id prefix 'gh-<N>' is reserved for synced GitHub issues")
        clean_actor = check_text(str(actor or "local").strip(), "actor", max_len=128)
        clean_reason: str | None = None
        if reason is not None:
            r_txt = str(reason).strip()
            if r_txt:
                clean_reason = check_text(r_txt, "reason", max_len=500)
        norm_add_labels = normalize_task_labels(list(add_labels)) if add_labels else ()
        ts = time.time() if now is None else now

        with self.db.write() as conn:
            proj = conn.execute(
                "SELECT 1 FROM projects WHERE project_id = ?", (project_id,)
            ).fetchone()
            if proj is None:
                raise NotFoundError(f"project not found: {project_id}")

            cur_seq = self._ensure_project_local_numbers_in_tx(conn, project_id, ts)
            row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, clean_old),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"task not found: {project_id}/{clean_old}")

            ctx = loads_strict_json(row["context_json"])
            fence_msg = has_active_delivery_fence(ctx, now=ts)
            if fence_msg:
                raise ConflictError(f"cannot rekey task {clean_old} while {fence_msg} is active")
            if _is_github_task(clean_old, ctx):
                raise ValidationError(f"cannot rekey GitHub-linked task: {clean_old}")

            exists_new = conn.execute(
                "SELECT 1 FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, clean_new),
            ).fetchone()
            if exists_new is not None:
                raise ConflictError(f"task already exists: {project_id}/{clean_new}")

            cur_local_num = row["local_number"]
            new_local_num = cur_local_num
            m_canon = _CANONICAL_LOCAL_TASK_ID_RE.fullmatch(clean_new)
            m_sem = _SEMANTIC_LOCAL_TASK_ID_RE.fullmatch(clean_new) if not m_canon else None
            req_num: int | None = None
            if m_canon:
                req_num = int(m_canon.group(1))
            elif m_sem and m_sem.group(1) != "GH":
                req_num = int(m_sem.group(2))
            if req_num is not None:
                if req_num <= 0 or req_num > MAX_LOCAL_TASK_NUMBER:
                    raise ValidationError(
                        f"local task_id number must be in 1..{MAX_LOCAL_TASK_NUMBER}: {clean_new}"
                    )
                if req_num != cur_local_num:
                    holder = conn.execute(
                        "SELECT task_id FROM tasks WHERE project_id = ? AND local_number = ? AND task_id != ?",
                        (project_id, req_num, clean_old),
                    ).fetchone()
                    if holder is not None:
                        raise ConflictError(
                            f"local task number {req_num} is already assigned to task '{holder['task_id']}'"
                        )
                    new_local_num = req_num
                    if cur_seq < req_num <= cur_seq + MAX_EXPLICIT_SEQ_JUMP:
                        self._set_local_seq_in_tx(conn, project_id, req_num, ts)
            if self._split_reserves(conn, project_id, clean_new, new_local_num):
                raise ConflictError(f"task ID or local number reserved for split: {clean_new}")
            if new_local_num is not None:
                ctx["local_number"] = int(new_local_num)

            existing_labels = [
                str(x).strip()
                for x in (ctx.get("labels") or [])
                if isinstance(x, str) and str(x).strip()
            ]
            existing_cf = {lbl.casefold() for lbl in existing_labels}
            added_labels: list[str] = []
            if norm_add_labels:
                merged_labels = list(existing_labels)
                for lbl in norm_add_labels:
                    if lbl.casefold() not in existing_cf:
                        merged_labels.append(lbl)
                        existing_cf.add(lbl.casefold())
                        added_labels.append(lbl)
                ctx["labels"] = list(normalize_task_labels(merged_labels))

            legacy_ids = [
                str(x).strip()
                for x in (ctx.get("legacy_task_ids") or [])
                if isinstance(x, str) and str(x).strip()
            ]
            if clean_old not in legacy_ids:
                legacy_ids.append(clean_old)
            ctx["legacy_task_ids"] = legacy_ids

            leases = _detach_paths(conn, project_id, clean_old, clean_new)
            conn.execute(
                "UPDATE tasks SET task_id = ?, context_json = ?, local_number = ?, updated_at = ? "
                "WHERE project_id = ? AND task_id = ?",
                (clean_new, canonical_text(ctx), new_local_num, ts, project_id, clean_old),
            )

            conn.execute("DELETE FROM resource_leases WHERE project_id = ? AND holder_task_id = ? AND expires_at <= ?",
                         (project_id, clean_new, ts))
            # Delivery tokens and receipts live on the message row, keyed by immutable message ID.
            for table, column in (("task_messages", "target_task_id"), ("task_messages", "from_task_id"),
                                  ("resource_leases", "holder_task_id")):
                conn.execute(f"UPDATE {table} SET {column} = ? WHERE project_id = ? AND {column} = ?",
                             (clean_new, project_id, clean_old))

            conn.execute("UPDATE resource_epochs SET holder_task_id = ? WHERE holder_project_id = ? AND holder_task_id = ?",
                         (clean_new, project_id, clean_old))

            for lease in leases:
                conn.execute(
                    "INSERT INTO path_leases(project_id, path_prefix, task_id, owner_thread, acquired_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        project_id,
                        str(lease["path_prefix"]),
                        clean_new,
                        str(lease["owner_thread"]),
                        float(lease["acquired_at"]),
                    ),
                )

            # Rewrite downstream depends_on_json references across the project.
            updated_dependents: list[str] = []
            dep_rows = conn.execute(
                "SELECT task_id, depends_on_json FROM tasks WHERE project_id = ? ORDER BY task_id ASC",
                (project_id,),
            ).fetchall()
            for dep_row in dep_rows:
                deps = loads_strict_json(dep_row["depends_on_json"])
                if not isinstance(deps, list) or clean_old not in deps:
                    continue
                rewritten: list[str] = []
                seen_dep: set[str] = set()
                for d in deps:
                    mapped = clean_new if d == clean_old else d
                    if mapped not in seen_dep:
                        seen_dep.add(mapped)
                        rewritten.append(mapped)
                dep_tid = str(dep_row["task_id"])
                conn.execute(
                    "UPDATE tasks SET depends_on_json = ?, updated_at = ? WHERE project_id = ? AND task_id = ?",
                    (canonical_text(rewritten), ts, project_id, dep_tid),
                )
                updated_dependents.append(dep_tid)
            _rewrite_consolidation_references(conn, project_id, clean_old, clean_new, ts)

            # Re-associate historical task audit rows so audit timeline follows the rekeyed task.
            audit_cur = conn.execute(
                "UPDATE audit_log SET entity_id = ? "
                "WHERE project_id = ? AND entity_type = 'task' AND entity_id = ?",
                (clean_new, project_id, clean_old),
            )
            updated_audit_rows = int(audit_cur.rowcount or 0)

            # Re-key CAS pins referencing this task (task_text slots & any direct task pins).
            updated_cas_pins = 0
            for slot in sorted(TASK_TEXT_SLOTS):
                old_owner = f"{project_id}:{clean_old}:{slot}"
                new_owner = f"{project_id}:{clean_new}:{slot}"
                conn.execute(
                    "DELETE FROM cas_pins WHERE owner_type = 'task_text' AND owner_id = ?",
                    (new_owner,),
                )
                pin_cur = conn.execute(
                    "UPDATE cas_pins SET owner_id = ? WHERE owner_type = 'task_text' AND owner_id = ?",
                    (new_owner, old_owner),
                )
                updated_cas_pins += int(pin_cur.rowcount or 0)
            old_direct_owner = f"{project_id}:{clean_old}"
            new_direct_owner = f"{project_id}:{clean_new}"
            direct_rows = conn.execute(
                "SELECT owner_type, sha256, created_at FROM cas_pins WHERE owner_id = ?",
                (old_direct_owner,),
            ).fetchall()
            for dr in direct_rows:
                conn.execute(
                    "DELETE FROM cas_pins WHERE owner_type = ? AND owner_id = ? AND sha256 = ?",
                    (dr["owner_type"], old_direct_owner, dr["sha256"]),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO cas_pins(owner_type, owner_id, sha256, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (dr["owner_type"], new_direct_owner, dr["sha256"], dr["created_at"]),
                )
                updated_cas_pins += 1

            # Update peripheral references: kv_state acceptance_review/in_progress & projects.config_json
            ip_row = conn.execute(
                "SELECT value_inline, value_cas_sha256 FROM kv_state "
                "WHERE project_id = ? AND namespace = 'acceptance_review' AND key = 'in_progress'",
                (project_id,),
            ).fetchone()
            if ip_row is not None:
                ip_val = self.db.unpack_json(ip_row["value_inline"], ip_row["value_cas_sha256"])
                if isinstance(ip_val, dict):
                    ip_changed = False
                    if isinstance(ip_val.get("task_ids"), list) and clean_old in ip_val["task_ids"]:
                        ip_val["task_ids"] = [clean_new if x == clean_old else x for x in ip_val["task_ids"]]
                        ip_changed = True
                    if isinstance(ip_val.get("reviewed_snapshots"), dict) and clean_old in ip_val["reviewed_snapshots"]:
                        ip_val["reviewed_snapshots"][clean_new] = ip_val["reviewed_snapshots"].pop(clean_old)
                        ip_changed = True
                    if isinstance(ip_val.get("active_runs"), dict):
                        for run_entry in ip_val["active_runs"].values():
                            if not isinstance(run_entry, dict):
                                continue
                            if isinstance(run_entry.get("task_ids"), list) and clean_old in run_entry["task_ids"]:
                                run_entry["task_ids"] = [clean_new if x == clean_old else x for x in run_entry["task_ids"]]
                                ip_changed = True
                            if isinstance(run_entry.get("reviewed_snapshots"), dict) and clean_old in run_entry["reviewed_snapshots"]:
                                run_entry["reviewed_snapshots"][clean_new] = run_entry["reviewed_snapshots"].pop(clean_old)
                                ip_changed = True
                    if ip_changed:
                        inline, digest = self.db.pack_json(ip_val)
                        conn.execute(
                            "UPDATE kv_state SET version = version + 1, value_inline = ?, value_cas_sha256 = ?, updated_at = ? "
                            "WHERE project_id = ? AND namespace = 'acceptance_review' AND key = 'in_progress'",
                            (inline, digest, ts, project_id),
                        )

            proj_cfg_row = conn.execute(
                "SELECT config_json FROM projects WHERE project_id = ?",
                (project_id,),
            ).fetchone()
            if proj_cfg_row is not None and proj_cfg_row["config_json"]:
                stored = loads_strict_json(proj_cfg_row["config_json"])
                pcfg = stored.get("config")
                if isinstance(pcfg, dict):
                    pcfg_changed = False
                    acc_cfg = review_post_land_cfg(pcfg)
                    if isinstance(acc_cfg.get("manual_acceptance_tasks"), list):
                        if clean_old in acc_cfg["manual_acceptance_tasks"]:
                            acc_cfg["manual_acceptance_tasks"] = [
                                clean_new if x == clean_old else x for x in acc_cfg["manual_acceptance_tasks"]
                            ]
                            pcfg_changed = True
                    mvs = pcfg.get("milestone_views")
                    if isinstance(mvs, list):
                        for mv in mvs:
                            if isinstance(mv, dict) and isinstance(mv.get("anchor_tasks"), list):
                                if clean_old in mv["anchor_tasks"]:
                                    mv["anchor_tasks"] = [
                                        clean_new if x == clean_old else x for x in mv["anchor_tasks"]
                                    ]
                                    pcfg_changed = True
                    if pcfg_changed:
                        conn.execute(
                            "UPDATE projects SET config_json = ?, updated_at = ? WHERE project_id = ?",
                            (canonical_text(stored), ts, project_id),
                        )

            audit_diff: dict[str, Any] = {
                "old_task_id": clean_old,
                "new_task_id": clean_new,
                "added_labels": added_labels,
                "updated_dependents": updated_dependents,
                "updated_leases": len(leases),
                "updated_audit_rows": updated_audit_rows,
                "updated_cas_pins": updated_cas_pins,
            }
            audit_id = self.db.append_audit(
                project_id=project_id,
                entity_type="task",
                entity_id=clean_new,
                action="task.rekey",
                actor=clean_actor,
                reason=clean_reason,
                diff=audit_diff,
                now=ts,
                conn=conn,
            )

            new_row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, clean_new),
            ).fetchone()
            updated_task = self._row_to_task(new_row)  # type: ignore[attr-defined]

        return {
            "old_task_id": clean_old,
            "new_task_id": clean_new,
            "task": updated_task.to_dict(),
            "added_labels": added_labels,
            "updated_dependents": updated_dependents,
            "updated_leases": len(leases),
            "updated_audit_rows": updated_audit_rows,
            "updated_cas_pins": updated_cas_pins,
            "audit_id": audit_id,
        }
