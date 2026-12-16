"""Offline manifest lint and read-only policy inspection."""

import json
import sys
from urllib.parse import urlencode
from difflib import SequenceMatcher
from pathlib import Path

from ..core.policy import effective_config
from ..core.projects import ProjectSpec
from ..plugins import default_registry
from ..pipeline.review_policy import pre_land_config
from .client import _q, _resolve_project_id


def add_arguments(sub):
    lint = sub.add_parser("lint", help="validate a project manifest offline")
    lint.add_argument("manifest", type=Path)
    lint.add_argument("--json", action="store_true")
    diff = sub.add_parser("diff", help="compare a manifest to the registered policy")
    diff.add_argument("manifest", type=Path)
    diff.add_argument("--project")
    explain = sub.add_parser("explain", help="explain verify, review and merge policy for changed files")
    explain.add_argument("--project")
    output = explain.add_mutually_exclusive_group()
    output.add_argument("--text", action="store_true", help="print the human-readable land checklist")
    output.add_argument("--json", action="store_true", help="print the structured plan (default for redirected output)")
    source = explain.add_mutually_exclusive_group(required=True)
    source.add_argument("--files", nargs="+")
    source.add_argument("--task", help="preview this task against a committed candidate")
    explain.add_argument("--base", help="target revision for --task")
    explain.add_argument("--commit", help="candidate revision for --task (default HEAD)")
    explain.add_argument("--label", nargs="+", action="extend", default=[])


def _load(path):
    spec = ProjectSpec.from_file(path)
    pre_land_config(spec, allow_metadata_only=True)
    default_registry().get(spec.adapter)
    return spec


def lint_manifest(args):
    spec = _load(args.manifest)
    print(json.dumps({"valid": True, "project_id": spec.project_id}) if args.json else f"{spec.project_id}: valid")
    return 0


def policy_diff(before, after, path=""):
    if before == after:
        return []
    changes = []
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(before.keys() | after.keys()):
            field = f"{path}.{key}" if path else key
            if key not in after:
                changes.append({"path": field, "change": "removed", "before": before[key]})
            elif key not in before:
                changes.append({"path": field, "change": "added", "after": after[key]})
            else:
                changes.extend(policy_diff(before[key], after[key], field))
    elif isinstance(before, list) and isinstance(after, list):
        if path == "config.verify.commands":
            def by_name(rows):
                return {row.get("name", f"check-{i + 1}"): row for i, row in enumerate(rows)}
            old, new = by_name(before), by_name(after)
            changes.extend(policy_diff(old, new, path))
            old_order = [name for name in old if name in new]
            new_order = [name for name in new if name in old]
            if old_order != new_order:
                changes.append({"path": path, "change": "reordered", "before": old_order, "after": new_order})
            return changes

        def keys(values):
            return [json.dumps(v, sort_keys=True) for v in values]
        for tag, i, j, k, end in SequenceMatcher(None, keys(before), keys(after), autojunk=False).get_opcodes():
            if tag == "equal":
                continue
            paired = min(j - i, end - k)
            for offset in range(paired):
                changes.extend(policy_diff(before[i + offset], after[k + offset], f"{path}[{k + offset}]"))
            for n in range(i + paired, j):
                changes.append({"path": f"{path}[{n}]", "change": "removed", "before": before[n]})
            for n in range(k + paired, end):
                changes.append({"path": f"{path}[{n}]", "change": "added", "after": after[n]})
    else:
        changes.append({"path": path, "change": "modified", "before": before, "after": after})
    return changes


def inspect_policy(args, client, emit):
    if args.action == "explain":
        pid = _resolve_project_id(args, client)
        from ..core.errors import ValidationError
        if getattr(args, "task", None):
            from .candidate_checks import preview_candidate
            if args.label:
                raise ValidationError("--task uses live labels and cannot use --label")
            plan = preview_candidate(client, pid, args.task, args.base, args.commit)
        else:
            if getattr(args, "base", None) or getattr(args, "commit", None):
                raise ValidationError("--base and --commit require --task")
            query = urlencode({"files": json.dumps(args.files), "labels": json.dumps(args.label)})
            plan = client.request("GET", f"/v1/projects/{_q(pid)}/guide?{query}")
        checklist = plan.get("land_checklist")
        summary = checklist.get("summary") if isinstance(checklist, dict) else None
        if isinstance(summary, list) and (args.text or (sys.stdout.isatty() and not args.json)):
            print("本次合入检查清单")
            for line in summary:
                print(f"- {line}")
        elif args.text:
            print("合入检查清单暂不可用：服务端未返回检查清单摘要")
        else:
            emit(plan)
        return 0

    new = _load(args.manifest)
    pid = args.project or new.project_id
    row = client.request("GET", f"/v1/projects/{_q(pid)}")["project"]
    spec = ProjectSpec(**{k: row[k] for k in ProjectSpec.__dataclass_fields__})
    old_policy = {**spec.to_dict(), "config": effective_config(spec)}
    new_policy = {**new.to_dict(), "config": effective_config(new)}
    emit({"project_id": pid, "changes": policy_diff(old_policy, new_policy)})
    return 0
