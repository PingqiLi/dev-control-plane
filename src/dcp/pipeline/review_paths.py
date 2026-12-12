"""Stage-specific path evidence for policy, finding attribution and settlement."""

from __future__ import annotations

from dataclasses import replace
import subprocess

from dcp.core.errors import ConflictError, ValidationError
from dcp.core.schema import sha256_json
from dcp.core.tasks.path_inputs import PathEvidence, candidate_paths, delivered_paths
from .path_evidence import git_delivery_paths


def receipt_identity(packet):
    """Fence a reconstructed review against a concurrent change to the settled pair."""
    ctx = packet.get("context") or {}
    summary = ctx.get("completion_summary")
    summary = summary if isinstance(summary, dict) else {}
    return sha256_json([ctx.get("last_settled_operation_id"), summary.get("path_operation_id"),
                        summary.get("base_sha"), summary.get("commit_sha"), summary.get("changed_files_complete"),
                        summary.get("changed_files")])


def landed_evidence(packet, workdir=None):
    """Require a service-owned settlement. A manual summary can name a real unrelated SHA."""
    ctx = packet.get("context") or {}
    summary = ctx.get("completion_summary") or {}
    operation = ctx.get("last_settled_operation_id")
    # Before path_operation_id the settlement was identified only in task context.
    trusted = bool(operation and isinstance(summary, dict)
                   and summary.get("path_operation_id", operation) == operation)
    evidence = delivered_paths(packet, expected_commit=packet.get("commit_sha"), trusted=trusted)
    if not trusted or evidence.status == "stale":
        return replace(evidence, paths=(), verified=False)
    if evidence.verified and evidence.paths:
        return evidence
    if workdir and evidence.base_sha and evidence.commit_sha:
        # A multi-commit fast-forward cannot be reconstructed from HEAD^ alone.
        try:
            return git_delivery_paths(workdir, base_sha=evidence.base_sha, commit_sha=evidence.commit_sha)
        except (OSError, UnicodeError, subprocess.SubprocessError, ConflictError, ValidationError):
            pass
    return replace(evidence, verified=False)


def candidate_evidence(snapshot, packet=None):
    """Use only a server operation or a pinned server packet, never a reviewer's report."""
    source = snapshot if "changed_files" in snapshot else packet or {}
    try:
        return candidate_paths(
            source.get("changed_files"), base_sha=source.get("authoritative_base_sha"),
            commit_sha=source.get("commit_sha"), verified=source.get("changed_files_verified") is True,
            complete=source.get("changed_files_complete", True),
            expected_base=snapshot.get("authoritative_base_sha"), expected_commit=snapshot.get("commit_sha"),
        )
    except ValidationError:
        return PathEvidence("candidate", (), "partial")


def review_inputs(evidence):
    """Keep raw files on the review packet and only the compact identity in hot rows."""
    return {
        "changed_files": list(evidence.paths),
        "changed_files_verified": bool(evidence.verified and evidence.paths),
        "review_path_evidence": {**evidence.as_dict(include_paths=False),
                                 "count": len(evidence.paths), "digest": sha256_json(sorted(evidence.paths))},
    }


def signoff_scope(task):
    """Return the declared safety floor and any actual files, plus uncertainty.

    Never read Git while settling a task under SQLite's writer. A caller that
    already reconstructed a bounded summary can supply that projection directly.
    """
    packet = task.to_dict() if hasattr(task, "to_dict") else task
    paths = set(packet.get("delivery_scope") or ()) | set(packet.get("owned_paths") or ())
    if "changed_files_verified" in packet:
        files = packet.get("changed_files") or ()
        paths.update(files)
        return paths, packet["changed_files_verified"] is not True or not files
    if packet.get("state") in ("awaiting_acceptance", "done", "escalated"):
        landed = landed_evidence(packet)
        paths.update(landed.paths)
        return paths, not landed.verified or not landed.paths
    return paths, False
