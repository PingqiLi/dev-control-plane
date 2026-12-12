"""Read-only projection of a local candidate against its live author contract."""
import json
from pathlib import Path
import shlex
from urllib.parse import urlencode

from ..core.errors import ValidationError
from ..core.tasks.models import paths_overlap
from ..core.schema import sha256_json
from ..pipeline.merge import candidate_delivery_path_changes
from .client import _find_git_toplevel, _q
from .contract_snapshot import compare_interfaces
from .workspace_guard import _git_text, read_local_claim_state


def _commit(root, ref, field):
    resolved = _git_text(root, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
    if resolved.returncode:
        raise ValidationError(f"Cannot resolve {field}. Fetch the current target and supply --base and --commit.")
    return resolved.stdout.strip()


def _card_refs(packet):
    mounts = {row["id"]: row for row in (packet.get("compound_mount") or {}).get("cards", [])}
    checks = {}
    for card in packet.get("compound_lessons", []):
        info = {**mounts.get(card["id"], {}), **card}
        ref = info.get("check_ref") or info["id"]
        checks.setdefault(ref, {"check_ref": ref, "verification": info.get("verification", "manual"),
                                **{k: info[k] for k in ("id", "card_version", "check", "trigger", "expected",
                                                        "matched_paths", "guard_test") if k in info}})
    return list(checks.values())


def interface_warnings(packet):
    """A freshly captured baseline can still describe incompatible declarations."""
    return [{key: peer.get(key) for key in ("task_id", "interface", "version", "risk", "references")}
            for peer in (packet.get("interface_contracts") or {}).get("peers", ())
            if peer.get("risk") in ("multiple_providers", "version_mismatch")]


def summarize_candidate(packet, paths, base, head, binding):
    checklist = packet["candidate_checklist"]
    plan = checklist.get("verification_plan", {})
    original = packet["land_checklist"]
    selected = {cmd["name"] for cmd in checklist.get("commands", [])}
    declared = {cmd["name"] for cmd in original.get("commands", [])}
    hard = [c for c in plan.get("criteria", []) if c["kind"] == "hard"]
    named = {p for c in hard for p in c["referenced_paths"]}
    gaps = sorted(set(paths) - named)
    scope = packet.get("delivery_scope") or packet.get("owned_paths") or ()
    expanded = [path for path in paths if not any(paths_overlap(path, old) for old in scope)]
    # Keep the external AC text out of the shell command and expose only the
    # applicable expectations, including explicit missing branches.
    criteria = packet.get("acceptance_criteria") or ()
    needs_evidence = [{"id": c["id"], "expected": criteria[c["index"]], "missing": c["missing"]}
                      for c in hard if c["missing"] and c["index"] < len(criteria)]
    interfaces = compare_interfaces(binding, packet)
    conflicts = interface_warnings(packet)
    cards = _card_refs(packet)
    identity = {k: packet[k] for k in ("project_id", "task_id", "spec_rev")}
    identity.update(base=base, head=head, plan=plan.get("fingerprint"),
                    interfaces=(packet.get("interface_contracts") or {}).get("fingerprint"),
                    cards=[(c["check_ref"], c.get("card_version")) for c in cards])
    # A completed verification alone attests neither the task revision nor the
    # caller/branch coverage. No local history is authoritative evidence.
    verify = shlex.join(["dcp", "verify", "--project", packet["project_id"], "--aggregate",
                         "task:" + packet["task_id"], "--base", base, "--commit", head, "--mode", "precheck"])
    summary = list(checklist.get("summary", []))
    if gaps:
        summary.append("以下改动尚未对应硬验收项，请核对真实入口、适用环境和恢复分支：" + "、".join(gaps))
    if expanded:
        summary.append("新增范围，请复核声明与租约：" + "、".join(expanded))
    summary += [f"待补证（{', '.join(c['missing'])}）{c['expected']}" for c in needs_evidence]
    if interfaces and interfaces["status"] != "unchanged":
        summary.append("接口基准已变更或未知，请先与对端确认并重跑共享契约测试。")
    for peer in conflicts:
        summary.append(f"并行接口需复核：{peer['interface']} / {peer['task_id']} ({peer['risk']})")
    if packet.get("spec_changed"):
        summary.append("任务契约已变更，请重新读取并核对。")
    summary += [f"核对经验卡 {c['id']}：{c.get('check', '')}" for c in cards]
    summary += ["本地差异预览没有执行验证。候选可供服务端读取后，可单独预检。", verify]
    return {**identity, "authoritative": False, "evidence": "unknown", "input_sha256": sha256_json(identity),
            "spec_changed": bool(packet.get("spec_changed")), "changed_files": paths,
            "new_checks": sorted(selected - declared), "no_longer_selected": sorted(declared - selected),
            "unmapped_paths": gaps, "outside_declared_scope": expanded, "missing_mappings": needs_evidence,
            "scenarios": plan.get("scenarios", {}), "checks_from_cards": cards, "interface_drift": interfaces,
            "interface_warnings": conflicts,
            "verify_command": verify, "land_checklist": {**checklist, "summary": summary}}


def preview_candidate(client, project, task_id, base_ref, head_ref):
    root = _find_git_toplevel(Path.cwd())
    if not root or not base_ref:
        raise ValidationError("Candidate preview requires a checkout and an explicit --base target")
    base = _commit(root, base_ref, "base")
    head = _commit(root, head_ref or "HEAD", "candidate")
    if _git_text(root, "merge-base", "--is-ancestor", base, head).returncode:
        raise ValidationError("Diverged base. Refresh the target and rebase the candidate before checking it.")
    paths, _ = candidate_delivery_path_changes(root, base, head)
    query = urlencode({"view": "candidate", "files": json.dumps(paths, ensure_ascii=False),
                       "base_sha": base, "commit_sha": head})
    if len(query) > 48000:
        raise ValidationError("Candidate path list exceeds the preview budget. Split the change or review it manually.")
    response = client.request("GET", f"/v1/projects/{_q(project)}/tasks/{_q(task_id)}/context?{query}")
    packet = response["context"]
    if not packet.get("candidate_checklist"):
        raise ValidationError("Candidate preview unavailable on this Core. Refresh the service and retry.")
    return summarize_candidate(packet, list(paths), base, head, read_local_claim_state(root))
