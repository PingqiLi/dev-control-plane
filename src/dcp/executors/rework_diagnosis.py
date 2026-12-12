"""Read-only diagnosis in one existing reviewer slot. No extra launch or verdict."""
from __future__ import annotations

from ..core.schema import sha256_json
from ..core.tasks.models import acceptance_contract_sha256, get_task_spec_rev


_FIELDS = ("trigger", "call_chain", "missed_branch", "regression_test", "minimal_fix")
DIAGNOSIS_SCHEMA = {
    "type": ["object", "null"], "additionalProperties": False, "required": list(_FIELDS),
    "properties": {key: {"type": "string"} for key in _FIELDS},
    "description": "Null unless assigned the root-cause role. Empty strings mean missing evidence.",
}


def with_diagnostic_role(prompt, job, packets, primaries, preferred_order):
    """Assign the first configured slot, keeping the same focus across retries and failover."""
    assigned = []
    for tid in job["task_ids"]:
        pkt = packets[tid]
        ctx = pkt.get("context") or {}
        if pkt.get("review_profile", "code_strict") != "code_strict":
            continue
        rejects = pkt.get("review_reject_count", ctx.get("review_reject_count"))
        if type(rejects) is not int or rejects < 1:
            continue
        slots = primaries[tid]
        first = next((pid for pid in preferred_order or () if pid in slots), slots[0] if slots else None)
        if first and job["origins"].get(tid) == first:
            assigned.append(tid)
    if not assigned:
        return prompt
    return (prompt + "\nRoot-cause diagnosis for " + ", ".join(assigned)
            + " only. Keep all ordinary review rules and the locked scope. If a defect persists or the fix "
              "introduces a regression, attach diagnosis to one blocking finding only. Give a minimal reproducer "
              "in trigger, the real call_chain, the missed_branch (symmetric environment or interrupted/replayed "
              "transition), a falsifiable regression_test with expected behavior, and the minimal_fix boundary. "
              "Use empty strings for missing facts. Do not request general refactoring, delegate, or edit code. "
              "Use null for every other finding. Diagnosis never changes the verdict.")


def _text(value, limit=300):
    return value.strip()[:limit] if isinstance(value, str) else ""


def review_findings(report, fingerprint, *, include_notes=False):
    """Keep advisory material out of frozen findings and compatibility payloads."""
    findings = []
    for item in report.get("findings") or []:
        if not isinstance(item, dict):
            continue
        normalized = {**item, "finding_id": item.get("finding_id") or fingerprint(item)}
        if not include_notes:
            normalized.pop("diagnosis", None)
        findings.append(normalized)
    return findings


def attach_diagnosis(task, record, report, decision, fingerprint):
    """Project one bounded advisory from this round's open evidence before atomic publication."""
    if decision["reject_count"] < 2 or record.get("verdict") != "reject" or not record.get("commit_sha"):
        return
    if report.get("infra_retryable") or report.get("review_profile", "code_strict") != "code_strict":
        return
    reported = review_findings(report, fingerprint, include_notes=True)
    active = set(record.get("open_finding_ids") or ())
    current = [f for f in reported if f.get("finding_id") in active]
    if not current:
        return
    # A frozen item retains its original wording. Use this round's observed failing branch.
    current.sort(key=lambda f: (not isinstance(f.get("diagnosis"), dict), f["finding_id"], _text(f.get("source"))))
    finding = current[0]
    raw = finding.get("diagnosis")
    note = {k: _text(raw.get(k)) if isinstance(raw, dict) else "" for k in _FIELDS}
    fid = finding["finding_id"]
    spec_rev = get_task_spec_rev(task.context)
    contract = acceptance_contract_sha256(task.acceptance, task.exploratory_acceptance)
    key = sha256_json([task.project_id, task.task_id, record["commit_sha"], spec_rev, contract, fid])
    previous = task.context.get("review_feedback") or {}
    prior = previous.get("diagnosis") or {}
    if isinstance(prior, dict) and prior.get("input_sha256") == key:
        note = {k: _text(prior.get(k)) for k in _FIELDS}
    record["diagnosis"] = {
        "input_sha256": key, "commit_sha": record["commit_sha"], "spec_rev": spec_rev,
        "acceptance_sha256": contract, "finding_id": fid, "reject_count": decision["reject_count"],
        "location": _text(finding.get("location"), 160), "observation": _text(finding.get("detail")),
        "source": _text(finding.get("source"), 120), **note,
        "missing": [k for k in _FIELDS if not note[k]],
    }
