"""Freeze the task contract and the individual goal targets at review start."""
from typing import Any

from ...core.tasks import TaskRecord, acceptance_contract_sha256


def review_inputs(
    task: TaskRecord, alignment: dict[str, Any] | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    comp = task.context.get("completion_summary")
    comp = comp if isinstance(comp, dict) else {}
    independent = comp.get("independent_review")
    independent = independent if isinstance(independent, dict) else {}
    if alignment is None:
        alignment = task.context.get("goal_alignment")
    alignment = alignment if isinstance(alignment, dict) else {}
    items = [
        item for item in alignment.get("unaccepted_items") or []
        if isinstance(item, dict) and (item.get("id") or item.get("code"))
    ]
    snapshot = {
        "commit_sha": str(comp.get("commit_sha") or independent.get("commit_sha") or ""),
        "description_cas_sha256": task.context.get("description_cas_sha256") or None,
        "issue_body_cas_sha256": task.context.get("issue_body_cas_sha256") or None,
        "acceptance_sha256": acceptance_contract_sha256(task.acceptance, task.exploratory_acceptance),
        "node_target_hashes": {str(item["id"]): item["review_target_sha256"] for item in items
                               if item.get("id") and item.get("review_target_sha256")},
        "node_ids": [str(item.get("id") or item.get("code")) for item in items],
    }
    return snapshot, items


def frozen_targets(live: dict, snapshots: list[dict]) -> dict[str, str] | None:
    """Retain targets whose full contract agrees with every supplied set of hashes."""
    frozen = [s["node_target_hashes"] for s in snapshots if "node_target_hashes" in s]
    if not frozen:
        return None
    return {nid: digest for nid, digest in live["node_target_hashes"].items()
            if all(isinstance(hashes, dict) and hashes.get(nid) == digest for hashes in frozen)}
_REQUIRED_REVIEW_SNAPSHOT_KEYS = (
    "commit_sha",
    "description_cas_sha256",
    "issue_body_cas_sha256",
    "acceptance_sha256",
    "node_ids",
)
