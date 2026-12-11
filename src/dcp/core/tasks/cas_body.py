"""Dual-slot cold CAS task text storage (`description` / `issue_body`), pins, and health checks."""

from __future__ import annotations

import hashlib
from typing import Any

from ..errors import NotFoundError, ValidationError
from ..schema import loads_strict_json
from .models import TASK_EXCERPT_CHARS, TASK_TEXT_SLOTS, normalize_task_text


class TaskCasBodyMixin:
    """Mixin managing compressed ContentStore storage and `cas_pins` ownership for task text slots."""

    db: Any

    def _stage_task_text(self, text: str | None) -> tuple[str | None, int, str]:
        """Write cold task text to compressed CAS OUTSIDE any SQLite write lock (strict lock order)."""
        if not text:
            return None, 0, ""
        ref = self.db.cas.put_text(text)
        return ref.sha256, ref.raw_bytes, text[:TASK_EXCERPT_CHARS]

    def _apply_task_text_pin(
        self,
        conn: Any,
        project_id: str,
        task_id: str,
        slot: str,
        sha256: str | None,
        ts: float,
    ) -> None:
        owner_id = f"{project_id}:{task_id}:{slot}"
        conn.execute(
            "DELETE FROM cas_pins WHERE owner_type = 'task_text' AND owner_id = ?",
            (owner_id,),
        )
        if sha256:
            self.db.pin_cas(conn, "task_text", owner_id, [sha256], now=ts)

    @staticmethod
    def _apply_text_slot_meta(
        ctx: dict[str, Any],
        slot: str,
        sha256: str | None,
        raw_bytes: int,
        excerpt: str,
        *,
        mark_synced_empty: bool = False,
    ) -> None:
        if sha256:
            ctx[f"{slot}_cas_sha256"] = sha256
            ctx[f"{slot}_bytes"] = int(raw_bytes)
            ctx[f"{slot}_excerpt"] = excerpt
            if slot == "issue_body":
                ctx.pop("issue_body_synced_empty", None)
        else:
            ctx.pop(f"{slot}_cas_sha256", None)
            ctx.pop(f"{slot}_bytes", None)
            ctx.pop(f"{slot}_excerpt", None)
            if slot == "issue_body" and mark_synced_empty:
                ctx["issue_body_synced_empty"] = True

    def read_task_text(
        self,
        project_id: str,
        task_id: str,
        slot: str,
        *,
        max_chars: int | None = None,
    ) -> dict[str, Any]:
        """Read cold task text strictly verified by `(project_id, task_id, slot, digest)` CAS owner pin."""
        if slot not in TASK_TEXT_SLOTS:
            raise ValidationError(f"unsupported task text slot: {slot}")
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT context_json FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"task not found: {project_id}/{task_id}")
            ctx = loads_strict_json(row["context_json"])
            digest = ctx.get(f"{slot}_cas_sha256")
            raw_bytes = int(ctx.get(f"{slot}_bytes") or 0)
            excerpt = str(ctx.get(f"{slot}_excerpt") or "")
            if not digest or not isinstance(digest, str):
                return {
                    "text": None,
                    "status": "empty",
                    "cas_sha256": None,
                    "bytes": 0,
                    "excerpt": "",
                }
            owner_id = f"{project_id}:{task_id}:{slot}"
            pin = conn.execute(
                "SELECT 1 FROM cas_pins WHERE owner_type = 'task_text' AND owner_id = ? AND sha256 = ?",
                (owner_id, digest),
            ).fetchone()
        if pin is None:
            return {
                "text": None,
                "status": "missing_cas",
                "cas_sha256": digest,
                "bytes": raw_bytes,
                "excerpt": excerpt,
            }
        try:
            full_text = self.db.cas.get_text(digest)
        except (NotFoundError, ValidationError):
            return {
                "text": None,
                "status": "missing_cas",
                "cas_sha256": digest,
                "bytes": raw_bytes,
                "excerpt": excerpt,
            }
        actual_bytes = raw_bytes or len(full_text.encode("utf-8"))
        if max_chars is not None and len(full_text) > max_chars:
            return {
                "text": full_text[:max_chars],
                "status": "truncated",
                "cas_sha256": digest,
                "bytes": actual_bytes,
                "excerpt": excerpt,
            }
        return {
            "text": full_text,
            "status": "complete",
            "cas_sha256": digest,
            "bytes": actual_bytes,
            "excerpt": excerpt,
        }

    def has_healthy_task_text(
        self,
        project_id: str,
        task_id: str,
        slot: str,
        *,
        expect_non_empty: bool,
        expected_text: str | None = None,
    ) -> bool:
        """Verify that the cached text slot is complete, readable, and matches expected digest when supplied."""
        if slot not in TASK_TEXT_SLOTS:
            return False
        expected_digest: str | None = None
        if expected_text is not None:
            norm_exp = normalize_task_text(expected_text, slot) if expected_text else ""
            if norm_exp:
                expected_digest = hashlib.sha256(norm_exp.encode("utf-8")).hexdigest()
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT context_json FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                return False
            ctx = loads_strict_json(row["context_json"])
            digest = ctx.get(f"{slot}_cas_sha256")
            if not expect_non_empty:
                return not digest and (slot != "issue_body" or bool(ctx.get("issue_body_synced_empty")))
            if not digest or not isinstance(digest, str):
                return False
            if expected_digest is not None and digest != expected_digest:
                return False
            owner_id = f"{project_id}:{task_id}:{slot}"
            pin = conn.execute(
                "SELECT 1 FROM cas_pins WHERE owner_type = 'task_text' AND owner_id = ? AND sha256 = ?",
                (owner_id, digest),
            ).fetchone()
            if pin is None:
                return False
        try:
            raw = self.db.cas.get_bytes(digest)
            raw.decode("utf-8")
            return True
        except Exception:
            return False
