"""Bound the indexed verification summary while preserving lossless cold details."""
from ..core.schema import DEFAULT_JSON_MAX_BYTES, canonical_text, loads_strict_json


def pack_summary(summary, cas):
    raw = canonical_text(summary)
    if len(raw) <= DEFAULT_JSON_MAX_BYTES:
        return raw, ()
    # Chunk at the store's actual object limit, including when a single step is huge.
    parts = [{"cas_sha256": cas.put_bytes(raw[i:i + cas.max_object_bytes].encode("ascii")).sha256}
             for i in range(0, len(raw), cas.max_object_bytes)]
    hot = {key: summary[key] for key in ("plan_digest", "mode", "status", "duration_seconds",
                                         "fail_fast", "workspace_bytes_written",
                                         "maintenance_operation_id", "integration_tree_sha",
                                         "base_sha", "lane_reuse_blocked") if key in summary}
    steps = summary.get("steps", [])
    hot.update(step_count=len(steps), summary_parts=parts, steps=[
        {"name": str(step.get("name", ""))[:120], "exit_code": step.get("exit_code"),
         "timed_out": step.get("timed_out", False), "cancelled": step.get("cancelled", False)}
        for step in steps[:16]
    ])
    result = canonical_text(hot)
    if len(result) > DEFAULT_JSON_MAX_BYTES:
        raise ValueError("verification summary index exceeds SQLite summary limit")
    return result, tuple(p["cas_sha256"] for p in parts)


def unpack_summary(raw, cas):
    # Allow pre-migration rows which were already written past the old reader limit.
    hot = loads_strict_json(raw, max_bytes=max(len(raw.encode("utf-8")), DEFAULT_JSON_MAX_BYTES))
    if "summary_parts" in hot:
        data = b"".join(cas.get_bytes(part["cas_sha256"]) for part in hot["summary_parts"])
        return loads_strict_json(data, max_bytes=len(data))
    return hot
