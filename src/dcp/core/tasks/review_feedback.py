"""Read-only review evidence shared by the author and independent reviewer."""
from __future__ import annotations

import math
import re
from typing import Any

from ..schema import sha256_json
from .models import get_task_spec_rev


def normalize_location(raw: str) -> str:
    path = str(raw or "").strip().strip("`'\"").replace("\\", "/")
    path = re.sub(r":\d+(?::\d+)?(?:-\d+)?$", "", path).strip()
    if " (" in path and path.endswith(")"):
        path = path.split(" (", 1)[0].strip()
    return re.sub(r"^(?:\./)+", "", path).strip("/")


def finding_fingerprint(item: dict[str, Any]) -> str:
    path = normalize_location(item.get("location") or item.get("file") or item.get("path") or "")
    summary = item.get("rule") or item.get("detail") or item.get("summary") or item.get("title") or ""
    return "F-" + sha256_json([path, " ".join(str(summary).casefold().split())])[:16]


def _timestamp(review):
    raw = review.get("at")
    try:
        value = float(raw) if not isinstance(raw, bool) else 0
    except (ValueError, TypeError, OverflowError):
        return 0
    return value if math.isfinite(value) and value > 0 else 0


def select_feedback(packet):
    """Prefer the newest usable round. Drop known wrong revisions and infrastructure-only retries.

    A different *next* commit is normal in re-review. Only use a known reviewed
    candidate for tie-breaking, never require it to equal the repair's new head.
    """
    ctx = packet.get("context") if isinstance(packet.get("context"), dict) else packet
    revision = get_task_spec_rev(ctx) if "spec_rev" in ctx else packet.get("spec_rev")
    summary = ctx.get("completion_summary") or {}
    landed = summary.get("commit_sha") if isinstance(summary, dict) else None
    candidates = []
    for source in ("last_acceptance_review", "review_feedback"):
        for data in (packet, ctx) if packet is not ctx else (ctx,):
            record = data.get(source)
            if not isinstance(record, dict) or not record or record.get("infra_retryable"):
                continue
            if record.get("verdict") not in ("pass", "reject", None):
                continue
            if record.get("infra_errors") and not (record.get("findings") or record.get("reviewer_verdicts")):
                continue
            if revision is not None and "spec_rev" in record and (
                type(record["spec_rev"]) is not int or record["spec_rev"] != revision
            ):
                continue
            ids = record.get("open_finding_ids")
            if not (record.get("verdict") or record.get("findings") or isinstance(ids, list)
                    or record.get("locked_finding_statuses") or record.get("commit_sha")):
                continue
            sha = record.get("commit_sha")
            # When timing is absent, prefer a settled closure for the same
            # candidate. A different pre-land head can supersede a past landing.
            key = (_timestamp(record), "spec_rev" in record, bool(landed and sha and sha != landed),
                   record.get("verdict") == "pass" or ids == [], isinstance(ids, list),
                   bool(sha), source == "review_feedback" and bool(sha))
            candidates.append((key, record))
    return max(candidates, key=lambda item: item[0])[1] if candidates else {}


def cleared(review):
    return review.get("verdict") == "pass" or review.get("open_finding_ids") == []


def closed_finding_ids(checks):
    """A conflicting or evidence-free assessment cannot retire a frozen entry."""
    closed, unresolved = set(), set()
    for check in checks:
        if isinstance(check, dict) and isinstance(fid := check.get("finding_id"), str) and fid:
            if check.get("status") == "closed" and str(check.get("evidence") or "").strip():
                closed.add(fid)
            else:
                unresolved.add(fid)
    return closed - unresolved


def open_items(review, *, locked=(), previous=()):
    """Join open IDs to their current anchors. Locks can fill missing fields but never overwrite newer text."""
    if cleared(review):
        return []
    ids = review.get("open_finding_ids")
    checks = review.get("locked_finding_statuses") or []
    by_id = {}
    for source in (locked, review.get("findings", previous)):
        for item in source if isinstance(source, (list, tuple)) else ():
            if isinstance(item, str) and item.strip():
                item = {"detail": item}
            if not isinstance(item, dict) or not item:
                continue
            fid = item.get("finding_id") or finding_fingerprint(item)
            if not isinstance(fid, str):
                continue
            if item.get("status") in ("closed", "resolved"):
                by_id.pop(fid, None)
                continue
            by_id[fid] = {**by_id.get(fid, {}), **item, "finding_id": fid}
    if isinstance(ids, list):
        return [by_id.get(fid, {"finding_id": fid}) for fid in dict.fromkeys(
            value for value in ids if isinstance(value, str) and value.strip()
        )]
    closed = closed_finding_ids(checks)
    return [item for fid, item in by_id.items() if fid not in closed]
