"""Pure projection of the contract and selected checks. Selection never attests coverage."""
from collections import Counter
import re

from ..errors import ValidationError
from ..schema import check_safe_relpath, sha256_json
from .models import acceptance_contract_sha256, paths_overlap


def _references(text):
    return re.findall(r"(?<!`)`([^`\n]+)`(?!`)", text)


def _literal_path(value):
    if not value or value.endswith("/") or re.search(r"[\\\s:*?`$|;&<>]", value):
        return None
    try:
        path = check_safe_relpath(value, "criterion path")
    except ValidationError:
        return None
    return path if path != "." and ".git" not in path.split("/") else None


def hard_path_references(hard, command_names, *, limit):
    """Extract only literal path candidates. The pipeline confirms file existence."""
    names = {}
    for item in hard:
        for raw in _references(item):
            path = _literal_path(raw)
            if path and path not in command_names and ("/" in path or "." in path):
                names[path] = None
                if len(names) >= limit:
                    return tuple(names)
    return tuple(names)


def verification_plan(hard, exploratory, paths, checklist):
    """Only literal references to selected paths or checks establish a proposed mapping.

    Criteria refer back to their original list by index. In particular, don't copy the
    task description, executable argv or untrusted evidence into another contract.
    """
    scope = sorted(set(paths))
    commands = checklist.get("commands", ())
    criteria = []
    occurrences = Counter()
    for kind, items in (("hard", hard), ("exploratory", exploratory)):
        for index, text in enumerate(items):
            key = sha256_json([kind, text])
            occurrences[key] += 1
            refs = set(_references(text))
            refs.update(path for raw in tuple(refs) if (path := _literal_path(raw)))
            named = [p for p in scope if p in refs]
            checks = [
                cmd["name"] for cmd in commands
                if cmd["name"] in refs or any(
                    paths_overlap(p, hit) for p in named for hit in cmd.get("matched", ())
                )
            ]
            missing = []
            if not named:
                missing.append("entrypoint")
            if not checks:
                missing.append("check")
            criteria.append({
                "id": f"{key[:16]}-{occurrences[key]}", "kind": kind, "index": index,
                "referenced_paths": named, "checks": checks, "missing": missing,
                "evidence": "unknown",
            })
    digest = acceptance_contract_sha256(hard, exploratory)
    identity = [1, digest, scope, commands, checklist["verification_status"]]
    if "path_evidence" in checklist:
        identity.append(checklist["path_evidence"])
    return {
        "version": 1, "advisory": True, "basis": checklist["basis"],
        "contract_sha256": digest,
        "fingerprint": sha256_json(identity),
        "criteria": criteria,
        "scenarios": {
            "normal": "从真实入口触发，按本项验收条件核对每个适用环境的可观察结果。",
            "failure": "在同一入口构造缺失或异常输入，核对拒绝行为与副作用。",
            "recovery": "在写入中断后恢复或重试，检查残留、重复执行和最终状态。",
        },
        "instructions": (
            "按 kind 和 index 回看原验收项。用反引号引用具体入口与检查名。匹配只表示候选检查。"
            "逐项确认入口、触发条件和预期结果，缺项补充测试或复现步骤。"
            "不适用的分支记为 not_applicable 并说明理由。探索项不阻断交付。"
            "仅采信绑定当前候选与验证计划的执行证据。"
        ),
    }
