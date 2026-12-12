"""Small, worktree-local baseline. Peers' credentials and prose never belong here."""


def snapshot(view):
    if not view:
        return None
    return {"fingerprint": view["fingerprint"], "declarations": view["declarations"],
            "status": view["status"], "peers": [
                {key: peer.get(key) for key in ("task_id", "interface", "role", "version", "contract_sha256", "commit_sha")}
                for peer in view["peers"]
            ]}


def compare_interfaces(binding, packet):
    """An observation alone cannot acknowledge a changed interface or a new owner."""
    baseline = (binding or {}).get("interface_snapshot")
    current = snapshot(packet.get("interface_contracts"))
    if not baseline and not current:
        return None
    same_claim = binding and binding.get("claim_token") and all(
        binding.get(key) == packet.get(key) for key in ("project_id", "task_id", "claim_token", "claimed_at"))
    if not baseline or not same_claim:
        return {"status": "unknown", "reason": "missing_claim_baseline"}
    if not current or baseline["fingerprint"] != current["fingerprint"]:
        return {"status": "changed", "before": baseline, "current": current}
    return {"status": "unknown" if current["status"] == "unknown" else "unchanged"}
