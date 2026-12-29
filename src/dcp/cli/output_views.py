"""Compact default CLI JSON views with `--raw` opt-in for full server payloads.

Every view keeps operational, workflow, and recovery semantics intact while
omitting bulk historical logs, duplicated fields, and static configuration
blobs. Pass `--raw` on any supported command to receive the unmodified server
payload.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from ..core.verification_evidence import verification_summary
from .errors import UsageError
from .hints import command
from .receipt_safety import public_receipt

_TERMINAL_TASK_STATES = frozenset({"done", "cancelled"})
_FAILING_STEP_STATUSES = frozenset({"failed", "error", "timed_out"})
_MAX_WORKLOG_ENTRIES = 10
_MAX_CHANGED_FILES = 20
_MAX_ARGV_JSON_CHARS = 160
_MAX_TAIL_EXCERPT_CHARS = 600


def emit_json(data: Any) -> int:
    """Serialize CLI JSON: pretty-printed for interactive terminals, compact otherwise."""
    data = public_receipt(data)
    if sys.stdout.isatty():
        print(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False))
    else:
        print(json.dumps(data, separators=(",", ":"), sort_keys=True, ensure_ascii=False))
    return 0


def add_raw_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--raw",
        action="store_true",
        help="emit the full success payload for trusted automation only (may contain credentials)",
    )


def add_raw_args(*parsers: argparse.ArgumentParser) -> None:
    for parser in parsers:
        add_raw_arg(parser)


def is_raw(args: Any) -> bool:
    return bool(getattr(args, "raw", False))


def add_task_list_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-q",
        "--query",
        default=None,
        help="case-insensitive substring filter matching task_id, title, or labels",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="maximum number of tasks to return",
    )
    add_raw_arg(parser)


def _merged_labels(task: dict[str, Any]) -> list[str]:
    ctx = task.get("context") if isinstance(task.get("context"), dict) else {}
    seen: set[str] = set()
    labels: list[str] = []
    for source in (task.get("labels"), ctx.get("labels")):
        if isinstance(source, list):
            for item in source:
                text = str(item).strip()
                if text and text not in seen:
                    seen.add(text)
                    labels.append(text)
    return labels


def _matches_task_query(task: dict[str, Any], needle: str) -> bool:
    if needle in str(task.get("task_id") or "").casefold():
        return True
    if needle in str(task.get("title") or "").casefold():
        return True
    return any(needle in label.casefold() for label in _merged_labels(task))


def compact_task_summary(task: dict[str, Any]) -> dict[str, Any]:
    """Build a lightweight summary entry for `dcp task list`."""
    ctx = task.get("context") if isinstance(task.get("context"), dict) else {}
    out: dict[str, Any] = {}
    for key in ("project_id", "task_id", "title", "state", "priority"):
        if key in task:
            out[key] = task[key]
    for key in ("local_number", "github_issue_number", "owner_thread"):
        val = task.get(key)
        if val is not None and val != "":
            out[key] = val
    labels = _merged_labels(task)
    if labels:
        out["labels"] = labels
    for key in ("depends_on", "dependency_links", "reserved_paths"):
        val = task.get(key)
        if isinstance(val, list) and val:
            out[key] = val
    scope = task.get("delivery_scope")
    owned = task.get("owned_paths")
    if isinstance(scope, list) and scope:
        out["delivery_scope"] = scope
    if isinstance(owned, list) and owned and owned != scope:
        out["owned_paths"] = owned
    acceptance = task.get("acceptance")
    if isinstance(acceptance, list) and acceptance:
        out["acceptance_count"] = len(acceptance)
    for key in (
        "spec_rev",
        "author_model",
        "blocked_reason",
        "block_kind",
        "defer_until",
        "escalation_kind",
        "escalation_reason",
        "rework_reason",
        "rework_priority",
        "requires_human_signoff",
    ):
        val = task.get(key) if task.get(key) is not None else ctx.get(key)
        if val is not None and val != "" and val is not False:
            out[key] = val
    for key in ("created_at", "updated_at"):
        if task.get(key) is not None:
            out[key] = task[key]
    return out


def format_task_list(
    resp: Any,
    *,
    query: str | None = None,
    limit: int | None = None,
    raw: bool = False,
) -> Any:
    if limit is not None and limit < 1:
        raise UsageError("--limit must be >= 1")
    if not isinstance(resp, dict) or not isinstance(resp.get("tasks"), list):
        return resp
    tasks = list(resp["tasks"])
    cleaned_query = str(query).strip().casefold() if query is not None else ""
    if cleaned_query:
        tasks = [t for t in tasks if isinstance(t, dict) and _matches_task_query(t, cleaned_query)]
    total_matched = len(tasks)
    truncated = limit is not None and total_matched > limit
    if limit is not None:
        tasks = tasks[:limit]
    formatted = tasks if raw else [compact_task_summary(t) if isinstance(t, dict) else t for t in tasks]
    result = {**resp, "tasks": formatted}
    if truncated:
        result["total"] = total_matched
        result["truncated"] = True
    return result


def compact_task_record(
    task: dict[str, Any],
    *,
    drop_terminal_checklist: bool = True,
    drop_description_excerpt: bool = False,
) -> dict[str, Any]:
    """Strip historical edit diffs and exact duplicates while keeping live task semantics."""
    out = dict(task)
    if drop_terminal_checklist and out.get("state") in _TERMINAL_TASK_STATES:
        out.pop("land_checklist", None)
    ctx = out.get("context")
    if isinstance(ctx, dict):
        new_ctx = dict(ctx)
        edit_history = new_ctx.pop("edit_history", None)
        if isinstance(edit_history, list) and edit_history:
            new_ctx["edit_history_count"] = len(edit_history)
        if drop_description_excerpt:
            new_ctx.pop("description_excerpt", None)
        if (
            "dependency_links" in out
            and "dependency_links" in new_ctx
            and new_ctx["dependency_links"] == out["dependency_links"]
        ):
            new_ctx.pop("dependency_links", None)
        worklog = new_ctx.get("worklog")
        if isinstance(worklog, list) and len(worklog) > _MAX_WORKLOG_ENTRIES:
            new_ctx["worklog_total"] = len(worklog)
            new_ctx["worklog_truncated"] = True
            new_ctx["worklog"] = worklog[-_MAX_WORKLOG_ENTRIES:]
        out["context"] = new_ctx
    return out


def format_task_show(resp: Any, *, raw: bool = False) -> Any:
    if raw or not isinstance(resp, dict):
        return resp
    out = dict(resp)
    has_complete_desc = (
        isinstance(out.get("description"), str)
        and bool(out["description"])
        and out.get("description_status") == "complete"
    )
    if isinstance(out.get("task"), dict):
        out["task"] = compact_task_record(
            out["task"],
            drop_terminal_checklist=True,
            drop_description_excerpt=has_complete_desc,
        )
    if (
        out.get("issue_body") is None
        and out.get("issue_body_status") in (None, "empty")
        and not out.get("issue_body_bytes")
    ):
        for key in ("issue_body", "issue_body_cas_sha256", "issue_body_bytes", "issue_body_status"):
            out.pop(key, None)
    if has_complete_desc:
        out.pop("description_bytes", None)
    return out


def format_task_mutation(resp: Any, *, raw: bool = False) -> Any:
    if raw or not isinstance(resp, dict):
        return resp
    out = dict(resp)
    if isinstance(out.get("task"), dict):
        out["task"] = compact_task_record(out["task"], drop_terminal_checklist=True)
    return out


def compact_operation_summary(op: dict[str, Any]) -> dict[str, Any]:
    """Build a compact row for `dcp operations list` without bulk payload/result trees."""
    payload = op.get("payload") if isinstance(op.get("payload"), dict) else {}
    result = op.get("result") if isinstance(op.get("result"), dict) else {}
    out: dict[str, Any] = {}
    for key in (
        "operation_id",
        "project_id",
        "kind",
        "state",
        "aggregate_key",
        "attempts",
        "version",
        "available_at",
        "created_at",
        "updated_at",
    ):
        if key in op:
            out[key] = op[key]
    for key in ("worker_id", "lease_until", "error", "pre_land_phase"):
        val = op.get(key)
        if val is not None and val != "":
            out[key] = val
    task_id = result.get("task_id") or payload.get("task_id")
    if task_id:
        out["task_id"] = task_id
    commit_sha = result.get("commit_sha") or payload.get("commit_sha")
    if commit_sha:
        out["commit_sha"] = commit_sha
    tc = result.get("task_completion") or result.get("task_settlement")
    if isinstance(tc, dict) and tc.get("state"):
        out["task_completion_state"] = tc["state"]
    if result.get("error_code"):
        out["error_code"] = result["error_code"]
    out.update(verification_summary(op))
    return out


def format_operations_list(resp: Any, *, raw: bool = False) -> Any:
    if raw or not isinstance(resp, dict) or not isinstance(resp.get("operations"), list):
        return resp
    return {
        **resp,
        "operations": [
            compact_operation_summary(op) if isinstance(op, dict) else op
            for op in resp["operations"]
        ],
    }


def print_operations_text(ops: list[dict[str, Any]]) -> None:
    print("STATE\tKIND\tOPERATION\tTASK\tATTEMPTS\tWORKER\tUPDATED")
    for op in ops:
        summary = compact_operation_summary(op) if isinstance(op, dict) else {}
        print(
            summary.get("state", "-"),
            summary.get("kind", "-"),
            summary.get("operation_id", "-"),
            summary.get("task_id") or "-",
            summary.get("attempts", "-"),
            summary.get("worker_id") or "-",
            summary.get("updated_at") or "-",
            sep="\t",
        )


def _compact_project_block(project: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in project.items() if k != "config"}
    cfg = project.get("config")
    if isinstance(cfg, dict):
        summary: dict[str, Any] = {}
        for key in ("delivery_mode", "task_authority"):
            if cfg.get(key) is not None:
                summary[key] = cfg[key]
        tasks_cfg = cfg.get("tasks") if isinstance(cfg.get("tasks"), dict) else {}
        for key in ("path_mode", "parallel_paths"):
            if tasks_cfg.get(key) is not None:
                summary[key] = tasks_cfg[key]
        gh_cfg = cfg.get("github_sync") if isinstance(cfg.get("github_sync"), dict) else {}
        if gh_cfg.get("enabled") is not None:
            summary["github_sync_enabled"] = bool(gh_cfg["enabled"])
        review_cfg = cfg.get("review") if isinstance(cfg.get("review"), dict) else {}
        pre = review_cfg.get("pre_land") if isinstance(review_cfg.get("pre_land"), dict) else {}
        post = review_cfg.get("post_land") if isinstance(review_cfg.get("post_land"), dict) else {}
        if pre.get("mode") is not None:
            summary["pre_land_review_mode"] = pre["mode"]
        if post.get("enabled") is not None:
            summary["post_land_review_enabled"] = bool(post["enabled"])
        if summary:
            out["policy_summary"] = summary
        out["config_omitted"] = True
    return out


def format_project_status(resp: Any, *, raw: bool = False) -> Any:
    if raw or not isinstance(resp, dict):
        return resp
    out = dict(resp)
    if isinstance(out.get("project"), dict) and "config" in out["project"]:
        out["project"] = _compact_project_block(out["project"])
    return out


def _compact_step(step: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    out = dict(step)
    trimmed_failures = False
    argv = out.get("argv")
    if isinstance(argv, list) and len(json.dumps(argv, ensure_ascii=False)) > _MAX_ARGV_JSON_CHARS:
        out.pop("argv", None)
        out["argv_count"] = len(argv)
    failed_nodeids: list[Any] = []
    ts = out.get("test_summary")
    if isinstance(ts, dict):
        new_ts = dict(ts)
        raw_nodeids = new_ts.get("failed_nodeids")
        if isinstance(raw_nodeids, list):
            failed_nodeids = raw_nodeids
        failures = new_ts.pop("failures", None)
        if isinstance(failures, list) and failures:
            new_ts["failures_count"] = len(failures)
            new_ts["failures_omitted"] = True
            trimmed_failures = True
        out["test_summary"] = new_ts
    exit_code = out.get("exit_code")
    status = str(out.get("status") or "").lower()
    is_failed = (isinstance(exit_code, int) and exit_code != 0) or status in _FAILING_STEP_STATUSES
    tail = out.get("tail_excerpt")
    if isinstance(tail, str):
        if not is_failed or failed_nodeids:
            out.pop("tail_excerpt", None)
            if is_failed and failed_nodeids:
                trimmed_failures = True
        elif len(tail) > _MAX_TAIL_EXCERPT_CHARS:
            out["tail_excerpt"] = "..." + tail[-_MAX_TAIL_EXCERPT_CHARS:]
            out["tail_excerpt_truncated"] = True
            trimmed_failures = True
    return out, trimmed_failures


def _failure_scope(ver, steps):
    """Keep confirmed failures separate from siblings stopped by fail-fast."""
    scope = {}
    for step in steps:
        if not isinstance(step, dict) or step.get("cached"):
            continue
        summary = step.get("test_summary") or {}
        if not isinstance(summary, dict):
            summary = {}
        if step.get("oom_killed"):
            kind = "resource_exhausted"
        elif step.get("cancelled") or step.get("stop_reason") == "fail_fast":
            kind = "interrupted"
        elif step.get("timed_out"):
            kind = "timeout"
        elif step.get("exit_code") in (125, 126, 127, 137, -9):
            kind = "infrastructure_interruption"
        elif summary.get("internal_error") or (summary and step.get("exit_code") == 3):
            kind = "pytest_internal_error"
        elif summary.get("failed") or summary.get("collect_errors"):
            kind = "test_failure"
        elif step.get("passed") is False:
            kind = "unknown"
        else:
            continue
        scope[str(step.get("name"))] = {"kind": kind, **{
            key: summary[key] for key in ("failed", "interrupted", "not_run") if key in summary
        }}
    for name in ver.get("skipped_lanes") or ():
        scope.setdefault(name, {"kind": "not_run"})
    if not scope and ver.get("status") == "failed":
        error = str(ver.get("error") or "")
        if error.startswith("capacity_rejected:"):
            scope["run"] = {"kind": "resource_exhausted"}
        elif error in ("interrupted_by_restart", "interrupted_stale_run", "interrupted_by_elastic_withdraw"):
            scope["run"] = {"kind": "infrastructure_interruption"}
    return scope


def _compact_verification(args: Any, pid: str, ver: dict[str, Any]) -> dict[str, Any]:
    out = dict(ver)
    steps = out.get("steps")
    any_trimmed = False
    if scope := _failure_scope(ver, steps if isinstance(steps, list) else []):
        out["failure_scope"] = scope
    if isinstance(steps, list):
        new_steps = []
        for item in steps:
            if isinstance(item, dict):
                compacted, trimmed = _compact_step(item)
                any_trimmed = any_trimmed or trimmed
                new_steps.append(compacted)
            else:
                new_steps.append(item)
        out["steps"] = new_steps
    run_id = out.get("run_id")
    if any_trimmed and isinstance(run_id, str) and run_id and "failures_command" not in out:
        out["failures_command"] = command(args, "failures", "list", "--project", pid, "--run-id", run_id)
    return out


def format_operation_receipt(args: Any, pid: str, receipt: Any, *, raw: bool = False) -> Any:
    """Compact heavy verification step tracebacks and duplicated attestation in operation receipts."""
    if raw or not isinstance(receipt, dict):
        return receipt
    out = dict(receipt)
    op = out.get("operation")
    if not isinstance(op, dict):
        return out
    new_op = dict(op)
    result = new_op.get("result")
    payload = new_op.get("payload")
    if isinstance(payload, dict):
        new_payload = dict(payload)
        if isinstance(result, dict) and "skip_ci_attestation" in result and "skip_ci_attestation" in new_payload:
            new_payload.pop("skip_ci_attestation", None)
        for field in ("changed_files", "added_files", "modified_files", "deleted_files"):
            files = new_payload.get(field)
            if isinstance(files, list) and len(files) > _MAX_CHANGED_FILES:
                new_payload[f"{field}_total"] = len(files)
                new_payload[field] = files[:_MAX_CHANGED_FILES]
        new_op["payload"] = new_payload
    if isinstance(result, dict):
        new_result = dict(result)
        if isinstance(new_result.get("steps"), list):
            compacted_root = _compact_verification(args, pid, new_result)
            new_result = compacted_root
        if isinstance(new_result.get("verification"), dict):
            new_result["verification"] = _compact_verification(args, pid, new_result["verification"])
        decision = new_result.get("decision")
        if isinstance(decision, dict) and isinstance(decision.get("verification"), dict):
            new_decision = dict(decision)
            new_decision["verification"] = _compact_verification(args, pid, decision["verification"])
            new_result["decision"] = new_decision
        new_op["result"] = new_result
    out["operation"] = new_op
    return out
