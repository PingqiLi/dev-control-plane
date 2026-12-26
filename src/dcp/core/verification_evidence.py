"""Small, display-safe summaries of verification and operator-reported evidence."""

from .schema import check_exact_keys, check_text, require


def local_checks(items, commit_sha):
    """Bind operator-provided descriptions to this candidate. Never execute the text."""
    require(isinstance(items, list) and len(items) <= 32, "local_checks must be a list of at most 32 checks")
    checks = []
    for index, item in enumerate(items):
        label = f"local_checks[{index}]"
        check_exact_keys(item, {"command", "result"}, label, optional={"commit_sha", "log_ref"})
        check_text(item["command"], f"{label}.command", max_len=1024)
        check_text(item["result"], f"{label}.result", max_len=256)
        if "log_ref" in item:
            check_text(item["log_ref"], f"{label}.log_ref", max_len=512)
        require(item.get("commit_sha", commit_sha) == commit_sha, f"{label}.commit_sha differs from candidate")
        checks.append({**item, "commit_sha": commit_sha})
    return checks


def _mapping(value):
    return value if isinstance(value, dict) else {}


def verification_summary(op):
    """Preserve provenance in compact views without including commands or attestation text."""
    if op.get("kind") not in ("verify", "deliver"):
        return {}
    result = _mapping(op.get("result"))
    payload = _mapping(op.get("payload"))
    decision = _mapping(result.get("decision"))
    verification = _mapping(decision.get("verification")) or _mapping(result.get("verification")) or result
    out = {}
    if result.get("ci_mode"):
        out["ci_mode"] = result["ci_mode"]
    if result.get("ci_mode") == "skip_ci_authorized":
        att = _mapping(result.get("skip_ci_attestation"))
        checks = att.get("local_checks") or []
        out["local_check_count"] = len(checks) if isinstance(checks, list) else 0
        out["prior_verify_status"] = _mapping(att.get("prior_verify")).get("status", "unknown")
        return {**out, "verification_kind": "authorized_skip"}
    if verification.get("run_id"):
        out["verification_run_id"] = verification["run_id"]
    mode = verification.get("mode") or payload.get("mode")
    steps = [s for s in verification.get("steps") or [] if isinstance(s, dict)]
    fresh = [s for s in steps if not (s.get("cached") or s.get("reused_from_run_id"))]
    if verification.get("skipped") or verification.get("status") == "skipped":
        kind = "skipped"
    elif mode in ("precheck", "targeted_rerun"):
        kind = mode
    elif verification.get("is_authoritative_ci") is False:
        kind = "non_authoritative"
    elif verification.get("reused_from_run_id"):
        kind = "reused"
    elif len(fresh) < len(steps):
        kind = "partial_reuse" if fresh else "reused"
    elif verification.get("status") == "passed" or result.get("ci_mode") == "verified":
        kind = "verified"
    else:
        kind = "unknown"
    out["verification_kind"] = kind
    if verification.get("reused_from_run_id"):
        out["reused_from_run_id"] = verification["reused_from_run_id"]
        out["reuse_reason"] = verification.get("reuse_reason")
    else:
        waits = [w for s in fresh if type(w := s.get("queue_wait_seconds")) in (int, float) and w > 0]
        if waits:
            out["max_queue_wait_seconds"] = max(waits)
    return out
