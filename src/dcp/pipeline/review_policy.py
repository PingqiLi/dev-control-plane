from __future__ import annotations

import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from dcp.core import ProjectSpec, TaskRecord, ValidationError
from dcp.core.policy import delivery_mode_for, validate_reviewer_references
from dcp.core.review_policy import (
    _safe_scope_path,
    candidate_reviewer_config,
    resolve_pre_land,
    resolve_review_profile_and_spec,
    review_post_land_cfg,
    review_pre_land_cfg,
    review_route as _review_route,
)
from dcp.executors import acceptance_batch_policy
from dcp.executors.acceptance_reviewer import (
    COMPLEMENTARY_FAMILIES,
    _landed_commit_sha,
    resolve_reviewer_profiles,
    select_failover_candidates,
    select_reviewers_for_author_family,
)


def ordered_exempt_labels(cfg: dict[str, Any]) -> list[str]:
    labels = {}
    for rule in cfg.get("profile_routing_rules", ()):
        if rule.get("profile") == "exempt":
            for label in rule.get("match_labels", ()):
                labels.setdefault(label.casefold(), label)
    for label in cfg.get("exempt_labels", ()):
        labels.setdefault(label.casefold(), label)
    return list(labels.values())


def exempt_label_set(cfg: dict[str, Any]) -> set[str]:
    return {label.casefold() for label in ordered_exempt_labels(cfg)}


def has_review_routing_policy(cfg: dict[str, Any]) -> bool:
    return any(cfg.get(key) for key in ("exempt_labels", "custom_review_profiles", "profile_routing_rules", "non_code_globs"))


def check_exempt_label_paths_warning(cfg: dict[str, Any], owned_paths: Sequence[str], labels: Sequence[str]) -> str | None:
    if exempt_label_set(cfg).isdisjoint(label.strip().casefold() for label in labels):
        return None
    offending = []
    for path in owned_paths:
        path = path.strip().strip("/") if isinstance(path, str) else ""
        if path and not _safe_scope_path(cfg, path):
            offending.append(path)
            if len(offending) == 3:
                break
    if offending:
        return (f"Code, executable, or protected paths: {', '.join(offending)}. If delivered, the exempt label "
                "will be ignored at land time and review will fail closed to code_strict.")
    return None


def estimate_task_review_profile(cfg: dict[str, Any], task: TaskRecord | dict[str, Any]) -> dict[str, Any]:
    packet = task.to_dict() if isinstance(task, TaskRecord) else task
    ctx = packet.get("context") or {}
    labels = ctx.get("labels") or packet.get("labels") or ()
    summary = ctx.get("completion_summary") or packet.get("completion_summary")
    delivered = summary.get("changed_files") if isinstance(summary, dict) else None
    if packet.get("state") in ("awaiting_acceptance", "done") and isinstance(delivered, list) and delivered:
        paths, basis = delivered, "delivered_changed_files"
    else:
        paths = [p for raw in packet.get("owned_paths") or () if (p := raw.strip().strip("/"))]
        basis = "owned_paths_and_labels" if paths else "no_paths_declared"
    profile, spec = "code_strict", None
    if paths:
        profile, spec = resolve_review_profile_and_spec(cfg, paths, packet, owned_scope=basis == "owned_paths_and_labels")
    result: dict[str, Any] = {
        "profile": profile, "basis": basis,
        "note": "Final routing at dcp land verifies actual Git changed_files and fails closed to code_strict.",
    }
    if spec and spec.get("mode") == "scoped_checklist":
        result.update(summary=spec["summary"], focus_checks=spec["focus_checks"],
                      allow_reject_on_major=spec["allow_reject_on_major"])
        if spec.get("explicitly_out_of_scope"):
            result["explicitly_out_of_scope"] = spec["explicitly_out_of_scope"]
    if warning := check_exempt_label_paths_warning(cfg, paths, labels):
        result["warning"] = warning
    if profile != "exempt" and (available := ordered_exempt_labels(cfg)) and all(_safe_scope_path(cfg, p) for p in paths):
        result["available_exempt_labels"] = available
        if "exempt_guidance" in cfg:
            result["exempt_guidance"] = cfg["exempt_guidance"]
    return result


def resolve_pre_land_review_profile(cfg, changed_files, task=None) -> str:
    return resolve_review_profile_and_spec(cfg, changed_files, task)[0]


def resolve_landed_review_profile(cfg, packet, workdir=None):
    """Route on delivered paths only. Older summaries could truncate at 64 paths."""
    ctx = packet.get("context") or {}
    summary = ctx.get("completion_summary") or {}
    files = summary.get("changed_files")
    if not isinstance(files, list) or not files or not summary.get("changed_files_complete", len(files) != 64):
        files = []
        sha = _landed_commit_sha(packet)
        if (workdir and re.fullmatch(r"[0-9a-f]{40}", sha)
                and any(cfg.get(k) for k in ("profile_routing_rules", "exempt_labels", "non_code_globs"))):
            try:
                diff = subprocess.run(
                    ["git", "-C", str(workdir), "diff-tree", "--root", "--first-parent", "-m", "-r",
                     "--no-renames", "--no-commit-id", "--name-only", "-z", sha, "--"],
                    capture_output=True, check=True, timeout=5,
                )
                files = [path for path in diff.stdout.decode().split("\0") if path]
            except (OSError, UnicodeError, subprocess.SubprocessError):
                pass  # A missing commit cannot establish a non-code exemption.
    return resolve_review_profile_and_spec(cfg, files, packet)


def _candidate_route(cfg, payload, task):
    files = payload.get("changed_files") if payload.get("changed_files_verified") is True else ()
    return _review_route(cfg, files, task)


def _candidate_profile(cfg, payload, task):
    return _candidate_route(cfg, payload, task)[0]


@dataclass(frozen=True)
class PreLandCI:
    head: str
    use_skip_ci: bool
    github_pr: bool
    skip_direct_done: bool
    skip_auto_split: bool

    @classmethod
    def for_candidate(cls, spec, payload):
        head = payload["commit_sha"]
        att = payload.get("skip_ci_attestation")
        merge = spec.config.get("merge") or {}
        cfg = review_pre_land_cfg(spec.config)
        authorized = (merge.get("allow_authorized_skip_ci") is True and isinstance(att, dict)
                      and att.get("authorized") is True and att.get("commit_sha") == head
                      and isinstance(att.get("reason"), str) and bool(att["reason"].strip()))
        github_pr = delivery_mode_for(spec.provider, spec.config) == "github_pr"
        if github_pr and (type(payload.get("pr_number")) is not int or payload["pr_number"] < 1):
            raise ValidationError("github_pr delivery requires a positive pr_number")
        return cls(head, authorized, github_pr, cfg.get("allow_skip_ci_direct_done") is True,
                   cfg.get("allow_skip_ci_auto_split") is True)

    def ci_ok(app, verification):
        return app.use_skip_ci or (verification is not None and verification.status == "passed"
                                    and verification.commit_sha == app.head)

    def allows_auto_split(app, profile):
        # Before verification this only authorizes preparing a plan. CAS requires ci_ok.
        if app.github_pr:
            return False
        if not app.use_skip_ci:
            return True
        return app.skip_direct_done and (profile == "artifact_integrity" or app.skip_auto_split)


def pre_land_config(spec: ProjectSpec) -> dict[str, Any]:
    cfg = resolve_pre_land(spec.config)
    candidate = candidate_reviewer_config(spec.config)
    review = review_post_land_cfg(candidate)
    if review.get("default_reviewers") or review.get("fallback_reviewers"):
        validate_reviewer_references(review, resolve_reviewer_profiles(candidate), section="review.pre_land")
    if cfg.get("reviewer_timeout_seconds") is not None and "timeout_seconds" in cfg:
        _validate_serial_review_budget(candidate, cfg["reviewer_timeout_seconds"], cfg["timeout_seconds"])
    return cfg


def _validate_serial_review_budget(config, per_reviewer, total):
    """Budget explicitly configured serial reviewer stages within one worker claim."""
    review = review_post_land_cfg(config)
    policy = acceptance_batch_policy(config)
    profiles = resolve_reviewer_profiles(config)
    disabled = policy["disabled_reviewers"]
    serial_policy = policy["execution_mode"] == "escalating" or any(
        k in review for k in ("enable_failover", "max_failover_attempts", "fallback_reviewers")
    )
    stages = 1
    families = {*COMPLEMENTARY_FAMILIES, policy["default_author_family"], *(p.resolved_family() for p in profiles.values())}
    for family in families:
        if policy["auto_route_by_author"]:
            primaries = select_reviewers_for_author_family(family, profiles, disabled_profiles=disabled)
        else:
            primaries = [profiles[k] for k in policy["default_reviewers"] if k not in disabled]
        if not primaries:
            continue
        # The first escalating reviewer runs alone. The rest can run together.
        first = int(policy["execution_mode"] == "escalating")
        workers = policy["max_workers"]
        waves = first + (len(primaries) - first + workers - 1) // workers
        if policy["enable_failover"] and serial_policy:
            # Budget the complete configured chain of eligible replacements.
            standbys = select_failover_candidates(
                [], [p.profile_id for p in primaries], available_profiles=profiles,
                disabled_profiles=disabled, author_families=(family,),
                allow_same_family_failover=policy["allow_same_family_failover"],
                max_candidates=policy["max_failover_attempts"],
            )
            waves += len(standbys)
        stages = max(stages, waves)
    if per_reviewer * stages > total:
        raise ValidationError(
            f"review.pre_land.timeout_seconds must cover {stages} serial reviewer attempts "
            f"({stages * per_reviewer:g} seconds)"
        )


def pre_land_repo_path(spec):
    return (spec.config.get("verify") or {}).get("repo_path") or (spec.config.get("goal_catalog") or {}).get("repo_path")
