"""Observe and consume the one family allowance in the existing settlement transaction."""
from dcp.core import NotFoundError
from dcp.core.policy import resolve_protected_paths
from dcp.core.review_policy import candidate_reviewer_config
from dcp.core.schema import sha256_json
from dcp.core.tasks.models import get_task_spec_rev, paths_overlap
from dcp.executors.acceptance_reviewer import finding_fingerprint
from dcp.executors.reviewer_profiles import infer_task_author_family, resolve_reviewer_profiles


def _confirmed_regressions(task, review, runs, policy, config):
    """An ID change requires trusted hunk evidence and independent matching model results."""
    verified = {e["finding_id"] for e in review.get("delta_evidence") or []
                if isinstance(e, dict) and e.get("status") == "verified" and e.get("finding_id")}
    if not verified or not isinstance(runs, list):
        return set()
    verified_items = {finding_fingerprint(f): f for f in review.get("findings") or []
                      if isinstance(f, dict) and f.get("scope") == "direct_regression"}
    profiles = resolve_reviewer_profiles(config)
    author, _ = infer_task_author_family(task.to_dict(), default_author_family=policy["default_author_family"],
                                         profiles=profiles)
    support = {}
    for run in runs:
        if not isinstance(run, dict) or run.get("ok") is not True:
            continue
        identity = run.get("profile") or {}
        profile = profiles.get(str(identity.get("id"))) if isinstance(identity, dict) else None
        if (not profile or profile.profile_id in policy["disabled_reviewers"] or profile.resolved_family() == author
                or profile.model != identity.get("model")):
            continue
        payload = run.get("payload")
        if not isinstance(payload, dict):
            continue
        for item in payload.get("results") or ():
            if not isinstance(item, dict) or item.get("task_id") != task.task_id or item.get("verdict") != "reject":
                continue
            for f in item.get("findings") or ():
                if not isinstance(f, dict) or f.get("scope") != "direct_regression" or f.get("severity") != "major":
                    continue
                fid = finding_fingerprint(f)
                claim = verified_items.get(fid)
                if (fid not in verified or not claim or any(claim.get(k) != f.get(k) for k in
                        ("location", "evidence_quote", "regression_cause"))):
                    continue
                if type(f.get("confidence")) in (int, float) and (
                        policy["min_reject_confidence"] <= f["confidence"] <= 1):
                    support.setdefault(fid, set()).add(profile.model.casefold())
    return {fid for fid, models in support.items() if len(models) >= 2}


def repair_inputs(app, conn, spec, task, review, policy, *, head, runs, profile, scope=None):
    """Read the family allowance under the settlement writer using authoritative task identity."""
    mode = policy.get("bounded_repair", "off")
    if mode == "off":
        return None
    ctx = task.context
    root = ctx.get("root_task_id") or ctx.get("split_from_task_id") or task.task_id
    try:
        parent = task if root == task.task_id else app.tasks.get(task.project_id, root, conn=conn)
    except NotFoundError:
        parent = None
    family_key = f"number:{parent.local_number}" if parent and parent.local_number else f"id:{root}"
    spent = not parent or bool(app.db.kv_get_in_tx(conn, task.project_id, "bounded_repair", family_key))
    checks = review.get("locked_finding_statuses") or ()
    reproduced = {item["finding_id"] for item in checks if isinstance(item, dict) and item.get("finding_id")
                  and item.get("status") == "reproducible" and str(item.get("evidence") or "").strip()}
    protected = resolve_protected_paths(spec.config)
    evidence = scope or {}
    files = set(task.owned_paths).union(evidence.get("changed_files") or ())
    risk = (profile != "code_strict" or review.get("questions") or review.get("infra_retryable")
            or ctx.get("requires_authorization") or review.get("requires_authorization")
            or (protected and evidence.get("changed_files_verified") is not True)
            or any(paths_overlap(path, p) for path in files for p in protected)
            or any(f.get("requires_authorization") or f.get("severity") == "blocker"
                   or f.get("scope") in ("data_integrity", "authorization", "security")
                   for f in review.get("findings") or [] if isinstance(f, dict)))
    contract = sha256_json([get_task_spec_rev(ctx), task.owned_paths, task.acceptance, task.exploratory_acceptance,
                            ctx.get("description_cas_sha256"), ctx.get("issue_body_cas_sha256")])
    return {"mode": mode, "root_task_id": root, "family_key": family_key, "scope_sha256": contract, "head": head, "spent": spent,
            "risk": bool(risk), "reproduced": reproduced,
            "confirmed_regressions": _confirmed_regressions(task, review, runs, policy,
                candidate_reviewer_config(spec.config) if task.state != "awaiting_acceptance" else spec.config)}


def consume_repair(app, conn, task, feedback):
    observation = feedback["rework_decision"].get("repair")
    if observation and observation["granted"]:
        app.db.kv_cas_put_in_tx(conn, task.project_id, "bounded_repair", observation["family_key"],
                                {"task_id": task.task_id, "commit_sha": feedback["commit_sha"],
                                 "review_fingerprint": feedback["review_fingerprint"]}, expected_version=0)
