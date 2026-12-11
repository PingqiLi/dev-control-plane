"""Docker names retain a human-readable prefix and distinguish complete run IDs."""
import hashlib
import re


def run_name(run_id: str) -> str:
    prefix = re.sub(r"[^A-Za-z0-9_.-]", "-", run_id[:16])
    if prefix == run_id:
        return prefix
    return f"{prefix}-{hashlib.sha256(run_id.encode()).hexdigest()[:12]}"


def sidecar_container_name(
    service_kind: str,
    run_id: str,
    idx: int,
    exec_tok: str,
    svc_idx: int,
) -> str:
    if service_kind == "postgres" and svc_idx == 0:
        return f"dcp-pg-{run_name(run_id)}-{idx}-{exec_tok}"
    safe_kind = re.sub(r"[^a-z0-9-]", "-", service_kind.lower())[:12].strip("-") or "svc"
    suffix = f"-{svc_idx}" if svc_idx > 0 else ""
    return f"dcp-svc-{safe_kind}-{run_name(run_id)}-{idx}{suffix}-{exec_tok}"
