"""Explain a failure from recorded controls on demand, without changing CI eligibility."""
from dataclasses import replace

from ..core.contracts import RunSpec
from ..core.errors import NotFoundError
from ..core.test_timings import normalize_lane_family
from .targeted_rerun import rewrite_command_for_targeted_nodeids


def _environment(db, row):
    """Match the executed lane including image, service budgets, limits and pytest options."""
    if not row or not row["evidence_cas_sha256"]:
        return None
    try:
        evidence = db.cas.get_json(row["evidence_cas_sha256"])
        plan = RunSpec.from_dict(evidence["plan"])
        if (plan.commit_sha != row["commit_sha"] or plan.project_id != row["project_id"]
                or plan.plan_digest != row["digest"]):
            return None
        lane = next(c for c in plan.commands if c.name == row["lane"])
        command = rewrite_command_for_targeted_nodeids(lane, (row["nodeid"],), preserve_selectors=True)
        if command is None:
            return None
        # Compare the same recorded node. Input paths describe coverage, not runtime.
        return (plan.repository_identity, plan.executor, plan.docker_image, plan.shared_cache_key,
                replace(command, name=normalize_lane_family(command.name), input_paths=()))
    except Exception:
        return None  # Old, missing or pruned evidence cannot establish equivalence.


def _compare(left, right):
    if not left or not right:
        return "unknown"
    if left != right:
        return "different_environment"
    return "comparable"


def compare_failure(db, project_id, case_id, *, operations=None):
    """Use the latest formal failure and at most one control and one subsequent rerun."""
    query = """
        SELECT o.project_id,o.run_id,o.operation_id,o.commit_sha,o.base_sha,o.lane,o.nodeid,o.outcome,o.occurred_at,o.error_fingerprint,
               v.evidence_cas_sha256,json_extract(v.summary_json,'$.plan_digest') AS digest,
               coalesce(json_extract(v.summary_json,'$.mode'),'') AS mode
          FROM test_failure_occurrences o
          JOIN verification_runs v ON v.project_id=o.project_id AND v.run_id=o.run_id
         WHERE o.project_id=? AND o.commit_sha=v.commit_sha
    """
    with db.read() as conn:
        def latest(predicate, *params):
            return conn.execute(
                query + " AND " + predicate + " ORDER BY o.occurred_at DESC, o.rowid DESC LIMIT 1",
                (project_id, *params),
            ).fetchone()

        source = latest("o.case_id=? AND mode NOT IN ('targeted_rerun','precheck') AND o.outcome='failed'", case_id)
        if not source:
            return {"classification": "unknown", "reason": "no_formal_failure"}
        base = source["base_sha"]
        if not base and operations and source["operation_id"]:
            # Older delivery receipts retained the authoritative base only on the operation.
            try:
                op = operations.get(project_id, source["operation_id"])
                if op.kind == "deliver" and op.payload.get("commit_sha") == source["commit_sha"]:
                    base = op.payload.get("authoritative_base_sha")
            except NotFoundError:
                pass
        # A different error gets a separate case. Match by commit and node, then
        # require the fingerprint too before calling a failure pre-existing.
        node = source["nodeid"]
        control = None
        if base and base != source["commit_sha"]:
            control = latest("o.commit_sha=? AND o.nodeid=? AND mode!='precheck'", base, node)
        rerun = latest("o.commit_sha=? AND o.nodeid=? AND mode='targeted_rerun' AND o.occurred_at>?",
                       source["commit_sha"], node, source["occurred_at"])
    original = _environment(db, source)
    baseline = _environment(db, control)
    result = {"run_id": source["run_id"], "commit_sha": source["commit_sha"], "base_sha": base,
              "classification": "unknown", "baseline_comparison": _compare(original, baseline)}
    if control:
        result.update(baseline_run_id=control["run_id"], baseline_outcome=control["outcome"])
        if result["baseline_comparison"] == "comparable":
            if control["outcome"] == "passed":
                result["classification"] = "new_regression"
            elif control["outcome"] == "failed" and control["error_fingerprint"] == source["error_fingerprint"]:
                result["classification"] = "preexisting_failure"
    if rerun:
        other = _environment(db, rerun)
        result["targeted_rerun"] = {
            "run_id": rerun["run_id"], "outcome": rerun["outcome"], "is_authoritative_ci": False,
            "scope": "recorded_node_only", "candidate_comparison": _compare(original, other),
            "baseline_comparison": _compare(baseline, other),
            "same_failure_on_base": bool(baseline and baseline == other and control["outcome"] == "failed"
                                         and rerun["outcome"] == "failed"
                                         and control["error_fingerprint"] == rerun["error_fingerprint"]),
        }
    return result
