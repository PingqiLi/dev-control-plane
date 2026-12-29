"""Explain the plan on the same host and plugin registry that execute it."""

import os
import subprocess
from itertools import islice

from .compound import attach_author_compound_lessons

from ...core.land_checklist import land_checklist
from ...core.errors import ValidationError
from ...core.policy import effective_config
from ...core.review_policy import candidate_reviewer_config, gated_review_route, public_review_settings, review_post_land_cfg, review_route
from ...core.schema import check_safe_relpath, loads_strict_json
from ...core.tasks.models import is_shared_non_exclusive_path, paths_overlap
from ...core.tasks.path_reservations import _PathReservations
from ...core.tasks.path_scope import find_paths_outside_owned, path_capabilities, resolve_path_scope_policy, sensitive_path
from ...core.tasks.path_inputs import candidate_paths
from ...core.tasks.verification_plan import verification_plan
from ...core.verify_policy import VerificationSkipped, matching_commands, require_selected_commands, string_list, validate_verify, verify_executor
from ...executors.acceptance_reviewer import (
    acceptance_batch_policy, configured_reviewers, is_manual_acceptance_task, resolve_reviewer_profiles,
    reviewer_policy_with_cooldowns,
)
from ...harnesses import HarnessRegistry
from ...pipeline.milestone_views import evaluate_task_acceptance_rule
from ...pipeline.path_evidence import opening_paths
from ...plugins.protocol import preview_wiring, resolve_merge_lock_key, resolve_review_mode
from ...pipeline.review_policy import pre_land_config


def _verification(spec, plugin, files, target, *, baseline=None, candidate=None, verifier=None, task_id=None):
    cfg = spec.config.get("verify", {})
    if spec.adapter == "generic.v1" and cfg.get("strategy", "commands") == "commands":
        validate_verify(cfg, generic=True)
        rules = list(matching_commands(cfg, files, "targeted"))
        commands = [command for command, _, _ in rules]
        executor = verify_executor(cfg)
        require_selected_commands(commands, cfg, executor=executor, changed_files=files, mode="targeted")
        reasons = [{"command": command.name, "paths": patterns, "matched": hits, "unconditional": not patterns}
                   for command, patterns, hits in rules]
        basis = {"required_workflows": cfg.get("required_workflows", [])} if executor == "github_actions" else {}
    else:
        repo = cfg.get("repo_path")
        if not repo:
            raise ValidationError("verify.repo_path required to inspect the workspace for this strategy")
        ref = f"refs/heads/{target}"
        commit = baseline
        if candidate:
            # The checkout may still be local. Never fetch or stage objects from a preview.
            obj = subprocess.run(
                ["git", "-C", repo, "cat-file", "-t", candidate], timeout=10,
                env={**os.environ, "GIT_NO_LAZY_FETCH": "1"}, capture_output=True, text=True,
            )
            if obj.returncode == 0 and obj.stdout.strip() == "commit":
                commit = candidate
        if not commit:
            rev = subprocess.run(["git", "-C", repo, "rev-parse", "--verify", ref],
                                 timeout=10, capture_output=True, text=True)
            if rev.returncode:
                raise ValidationError(f"cannot resolve verify.repo_path {repo!r} at {ref!r}")
            commit = rev.stdout.strip()
        if candidate and verifier is not None:
            run = verifier.build_run_spec(spec, plugin, aggregate_key=f"task:{task_id}", commit_sha=commit,
                                          source_repo_path=repo, changed_files=files)
        else:
            run = plugin.verify.build_run_spec(spec, aggregate_key="explain", commit_sha=commit,
                                               source_repo_path=repo, changed_files=files)
        commands, reasons, executor = run.commands, list(run.reasons), run.executor
        basis = {"commit_sha": commit, "ref": ref}
    return {**basis, "executor": executor, "commands": [{"name": c.name, "cmd": list(c.argv), "stage": c.stage} for c in commands],
            "reasons": reasons}


def explain_policy(spec, plugin, query):
    files = loads_strict_json(query["files"])
    labels = string_list(loads_strict_json(query.get("labels", "[]")), "labels")
    if not isinstance(files, list) or not files:
        raise ValidationError("files must be a non-empty list")
    files = tuple(check_safe_relpath(f, f"files[{i}]") for i, f in enumerate(files))
    return _plan(spec, plugin, files, {"task_id": "(explain)", "labels": labels}, "changed_files")


def _preview_paths(spec, task, evidence, raw, query, db):
    """A read-only prediction. Only Land may classify additions from authoritative Git."""
    indexes = loads_strict_json(query["added_indices"]) if "added_indices" in query else None
    if "added_indices" in query and (
        not isinstance(indexes, list) or len(indexes) > len(raw)
        or any(type(i) is not int or not 0 <= i < len(raw) for i in indexes)
        or len(set(indexes)) != len(indexes) or len(raw) != len(evidence.paths)
    ):
        raise ValidationError("added_indices must be distinct indexes into a unique candidate path list")
    files = evidence.paths
    added = {files[i] for i in indexes or ()}
    plan = task.planned_paths
    policy = resolve_path_scope_policy(spec.config)
    caps = path_capabilities(spec.config)
    known = bool(indexes is not None and evidence.base_sha and evidence.commit_sha and db is not None)
    advice = {"version": 1, "mode": caps["mode"], "automatic_delivery": caps["automatic_delivery"],
              "authoritative": False, "inputs_complete": known}
    blocked = set()
    if db is not None and files:
        with db.read() as conn:
            conn.execute("BEGIN")
            leases = _PathReservations(conn, spec.project_id, excluding=task.task_id)
            conflicts = [{"path": p, "holder_task_id": tid} for p, _, tid, _ in islice(
                leases.delivery_conflicts(files, added, plan), 17)]
        if len(conflicts) > 16:
            advice["conflicts_truncated"] = True
            advice["inputs_complete"] = known = False
        if conflicts:
            advice["conflicts"] = conflicts[:16]
            blocked.update(item["path"] for item in conflicts)
    denied = set(find_paths_outside_owned(files, plan, added_paths=added, policy=policy))
    for path in files:
        if sensitive_path(path, policy):
            advice.setdefault("protected", []).append(path)
        if is_shared_non_exclusive_path(path, shared_patterns=plan):
            continue
        if not known:
            key = "unknown"
        elif path in denied:
            key = "requires_declaration"
        elif path in blocked:
            continue
        elif caps["automatic_delivery"]:
            key = "automatic"
        elif policy.mode == "legacy" and path in added and plan:
            key = "new_file_exception"
        else:
            key = "unknown"
        advice.setdefault(key, []).append(path)
    return advice


def preview_task_checks(spec, plugin, task, packet, query, *, db=None, verifier=None):
    """Project only. A preview is not a recorded exposure or a delivery attempt."""
    raw = loads_strict_json(query.get("files", "null"))
    if not isinstance(raw, list) or len(raw) > 1000:
        raise ValidationError("preview requires a list of at most 1000 changed files")
    evidence = candidate_paths(raw, base_sha=query.get("base_sha"), commit_sha=query.get("commit_sha"))
    paths = evidence.paths
    prediction = _plan(spec, plugin, paths, task.to_dict(), "changed_files",
                       candidate=evidence.commit_sha, verifier=verifier)
    checklist = prediction["land_checklist"]
    if evidence.commit_sha and (used := prediction["verify"].get("commit_sha")):
        exact = used == evidence.commit_sha
        checklist["verification_source"] = {"commit_sha": used, "basis": "candidate" if exact else "target_branch"}
        if not exact:
            checklist["summary"].insert(0, f"服务端尚无法读取候选，验证步骤按目标分支 {used[:12]} 估算，实际分流可能不同。")
    wiring = preview_wiring(plugin, spec, base_sha=evidence.base_sha, head_sha=evidence.commit_sha,
                            changed_files=paths)
    if wiring:
        checklist["wiring"] = wiring
        if wiring["status"] == "failed":
            names = [item["file"] for key in ("orphan_modules", "hollow_kwargs") for item in wiring.get(key, [])]
            checklist["summary"].insert(0, "候选接线检查未通过，请核对生产调用方或空参数：" + "、".join(names))
        elif wiring["status"] == "unavailable":
            checklist["summary"].append("未检查生产接线，请确认服务端能读取基线和候选提交。")
    checklist["path_advisory"] = _preview_paths(spec, task, evidence, raw, query, db)
    if checklist["path_advisory"].get("protected") and not checklist.get("protected_paths"):
        checklist["summary"] = [line for line in checklist["summary"] if line != "未命中受保护路径"]
    checklist["path_evidence"] = evidence.as_dict(include_paths=False)
    checklist["verification_plan"] = verification_plan(task.acceptance, task.exploratory_acceptance, paths, checklist)
    packet["candidate_checklist"] = checklist
    attach_author_compound_lessons(packet, spec, task, author_view=True, path_evidence=evidence)


def task_land_checklist(spec, plugin, task):
    packet = task.to_dict()
    evidence = opening_paths(spec, task)
    paths = evidence.paths
    basis = "opening_paths" if evidence.entrypoints else "delivery_scope" if paths else "no_paths_declared"
    checklist = _plan(spec, plugin, paths, packet, basis, baseline=evidence.base_sha)["land_checklist"]
    if evidence.entrypoints or not evidence.complete:
        checklist["path_evidence"] = evidence.as_dict(include_paths=False)
        if evidence.entrypoints:
            checklist["summary"][0] = "按基线已核实的验收入口及预计路径推荐，合入时以实际改动为准"
    # A legacy project without a selector already has the error in summary.
    # Keep unattended author packets compact instead of repeating empty mappings.
    if not spec.config.get("verify") and checklist["verification_status"] == "unavailable":
        checklist["verification_plan"] = {"version": 1, "status": "unavailable"}
    else:
        checklist["verification_plan"] = verification_plan(
            task.acceptance, task.exploratory_acceptance, paths, checklist,
        )
    return checklist


def _reviewer_families(config, packet, *, pre_land):
    registry = HarnessRegistry(config)
    policy = reviewer_policy_with_cooldowns(acceptance_batch_policy(config, registry=registry), ())
    available = resolve_reviewer_profiles(config, registry=registry)
    _, profiles = configured_reviewers(packet, policy, available, pre_land=pre_land)
    return list(dict.fromkeys(p.resolved_family() for p in profiles))


def _signoff(spec, plugin, files, packet):
    rule = evaluate_task_acceptance_rule(spec, {**packet, "owned_paths": files})
    reasons = list(rule["reasons"]) if rule["requires_human_signoff"] else []
    ctx = packet.get("context") or {"labels": packet.get("labels", [])}
    if ctx.get("requires_human_signoff") or isinstance(ctx.get("human_signoff_pending"), dict):
        reasons.append("任务已要求人工签收")
    post = review_post_land_cfg(spec.config)
    if is_manual_acceptance_task({**packet, "context": ctx}, post.get("manual_acceptance_tasks", ())):
        reasons.append("任务要求人工验收")
    alignment = ctx.get("goal_alignment") or {}
    bound = set(alignment.get("all_bound_ids") or ()) | set(alignment.get("all_bound_codes") or ())
    if plugin.acceptance and plugin.acceptance.requires_human_signoff(spec, packet["task_id"], tuple(sorted(bound))):
        reasons.append("项目验收策略要求人工签收")
    return {"requires_human_signoff": bool(reasons), "reasons": reasons}


def _plan(spec, plugin, files, packet, basis, *, baseline=None, candidate=None, verifier=None):
    config = effective_config(spec)
    packet = {**packet, "changed_files": list(files)}
    target = config.get("merge", {}).get("target_branch", spec.default_branch)
    try:
        verify = _verification(spec, plugin, files, target, baseline=baseline, candidate=candidate,
                               verifier=verifier, task_id=packet["task_id"])
    except (ValidationError, OSError, subprocess.SubprocessError) as exc:
        verify = {"status": "skipped" if isinstance(exc, VerificationSkipped) else "unavailable",
                  "commands": [], "reason": str(exc)}

    def lock_for(paths):
        return resolve_merge_lock_key(plugin.merge, spec, target_branch=target, changed_files=paths)

    serial, lock = lock_for(files)
    pre = pre_land_config(spec)
    profile, _, rule = review_route(pre, files, packet, owned_scope=basis != "changed_files")
    op_lock = lock if serial or config.get("merge", {}).get("serialize_deliver_verify") else None
    skip, high_risk = gated_review_route(pre, files, packet, op_lock, owned_scope=basis != "changed_files")
    mode = pre.get("mode", "off")
    if not rule:
        if profile == "artifact_integrity":
            rule = {"non_code_globs": pre["non_code_globs"]}
        elif profile == "exempt":
            rule = {"exempt_labels": pre["exempt_labels"]}
        else:
            rule = "default review profile"
    protected = {p: [f for f in files if paths_overlap(f, p)] for p in config["protected_paths"]}
    result = {
        "project_id": spec.project_id, "delivery_mode": config["delivery_mode"],
        "verify": verify,
        "review": {**public_review_settings(config), "mode": resolve_review_mode(spec, plugin.review),
                   "pre_land": {"mode": mode, "profile": profile, "high_risk": high_risk, "reason": rule,
                                "gated_skip_reason": skip if mode == "gated" else None}},
        "protected_paths": {p: hits for p, hits in protected.items() if hits},
        "merge": {"serialized": bool(op_lock), "lock_key": lock, "target_branch": target,
                  "matched_files": [f for f in files if lock_for((f,))[0]]},
    }
    route = {}
    post = result["review"]["post_land"]
    if profile != "exempt":
        if post.get("enabled", True):
            route["post_land"] = _reviewer_families(config, packet, pre_land=False)
        if mode == "shadow" or (mode == "gated" and not skip):
            pre_config = candidate_reviewer_config(config)
            route["pre_land"] = _reviewer_families(pre_config, packet, pre_land=True)
    # An acceptance reference can suggest a check but cannot impose signoff.
    # Likewise a narrow preview cannot erase signoff on the declared plan.
    declared = packet.get("delivery_scope") or packet.get("owned_paths") or ()
    signoff_paths = tuple(dict.fromkeys((*declared, *files))) if basis == "changed_files" else declared
    signoff = _signoff(spec, plugin, signoff_paths, packet)
    result["land_checklist"] = land_checklist(verify, result["review"], result["protected_paths"], signoff, route,
                                              basis=basis)
    return result
