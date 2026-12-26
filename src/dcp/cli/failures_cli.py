"""CLI commands for querying CI test failure history, recording notes, and fail-closed targeted reruns."""

from __future__ import annotations

import sys
import time
from typing import Any
from urllib.parse import quote, urlencode

from ..core.errors import ValidationError


def _q(val: str) -> str:
    return quote(str(val), safe="")


def _render_cases_markdown(project_id: str, cases: list[dict[str, Any]]) -> str:
    lines = [
        f"# CI Test Failures (`{project_id}`)",
        "",
        "| Case ID | Status | Last outcome | Node ID | Phase | Occurrences | Last Commit | Raw Evidence | Note |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for c in cases:
        note = str(c.get("note") or "").replace("|", "\\|").replace("\n", " ")[:120]
        commit = str(c.get("last_commit_sha") or "")[:12]
        raw_st = str(c.get("raw_evidence_status") or "unavailable")
        node = str(c.get("nodeid") or "").replace("|", "\\|")
        lines.append(
            f"| `{c['case_id']}` | `{c['status']}` | `{c.get('last_outcome') or 'unknown'}` | `{node}` | `{c['phase']}` | "
            f"{c['occurrence_count']} (recur:{c['recurrence_count']}) | `{commit}` | `{raw_st}` | {note} |"
        )
    if not cases:
        lines.append("| — | — | — | (no matching failure cases) | — | — | — | — | — |")
    return "\n".join(lines) + "\n"


def register_failures_commands(sub: Any, add_project_arg: Any) -> None:
    p = sub.add_parser(
        "failures",
        help="query CI test failure history, attach notes, and run fail-closed targeted reruns",
    )
    fsub = p.add_subparsers(dest="action", required=True)

    p_list = fsub.add_parser("list", help="list recorded CI test failure cases")
    add_project_arg(p_list)
    p_list.add_argument("--status", choices=("open", "resolved", "unknown"), default=None)
    p_list.add_argument(
        "--last-outcome", dest="last_outcome", choices=("passed", "failed", "unknown", "interrupted"), default=None
    )
    p_list.add_argument("--task-id", default=None)
    p_list.add_argument("--run-id", default=None)
    p_list.add_argument("--lane", default=None)
    p_list.add_argument("--nodeid", default=None)
    p_list.add_argument("--commit", dest="commit_sha", default=None)
    p_list.add_argument("--limit", type=int, default=100)
    p_list.add_argument("--format", choices=("json", "markdown"), default="json")

    p_show = fsub.add_parser("show", help="show one failure case and its chronological occurrence history")
    add_project_arg(p_show)
    p_show.add_argument("case_id", help="test failure case ID (fc-...)")
    p_show.add_argument("--occurrence-limit", type=int, default=200)

    p_note = fsub.add_parser("note", help="attach a human note or mark a failure case resolved/open")
    add_project_arg(p_note)
    p_note.add_argument("case_id", help="test failure case ID (fc-...)")
    p_note.add_argument("--note", default=None, help="plain human remark (pass empty string to clear)")
    st_group = p_note.add_mutually_exclusive_group()
    st_group.add_argument("--resolve", action="store_true", help="mark case resolved")
    st_group.add_argument("--reopen", action="store_true", help="reopen a resolved case")
    p_note.add_argument("--run-id", dest="resolved_run_id", default=None, help="optional passing run ID")
    p_note.add_argument("--commit", dest="resolved_commit_sha", default=None, help="optional passing commit SHA")

    p_rerun = fsub.add_parser("rerun", help="queue a fail-closed managed targeted rerun for exact pytest node IDs")
    add_project_arg(p_rerun)
    p_rerun.add_argument("--case-id", action="append", dest="case_ids", default=[])
    p_rerun.add_argument("--nodeid", action="append", dest="nodeids", default=[])
    p_rerun.add_argument("--run-id", default=None)
    p_rerun.add_argument("--task-id", default=None)
    p_rerun.add_argument("--lane", default=None)
    p_rerun.add_argument("--commit", dest="commit_sha", default=None)
    p_rerun.add_argument("--base", dest="base_sha", default=None)
    p_rerun.add_argument("--aggregate", dest="aggregate_key", default=None)
    p_rerun.add_argument("--wait", action="store_true", help="poll queued operation until terminal state")
    p_rerun.add_argument("--timeout", type=float, default=300.0, help="wait timeout seconds")


def _wait_for_operation(client: Any, pid: str, op_id: str, timeout: float) -> tuple[dict[str, Any], bool]:
    deadline = time.monotonic() + max(0.1, float(timeout))
    while True:
        observed = client.request("GET", f"/v1/projects/{_q(pid)}/operations/{_q(op_id)}")
        op = observed.get("operation") if isinstance(observed, dict) else None
        state = str((op or {}).get("state") or "")
        if state in ("succeeded", "failed", "cancelled", "uncertain"):
            return observed, False
        if time.monotonic() >= deadline:
            return observed, True
        time.sleep(0.25)


def run_failures_command(args: Any, *, client: Any, emit: Any, resolve_project_id: Any) -> int:
    pid = resolve_project_id(args, client)
    action = args.action

    if action == "list":
        params = {
            k: v
            for k in ("status", "last_outcome", "task_id", "run_id", "lane", "nodeid", "commit_sha", "limit")
            if (v := getattr(args, k, None)) is not None
        }
        qs = ("?" + urlencode(params)) if params else ""
        res = client.request("GET", f"/v1/projects/{_q(pid)}/test-failures{qs}")
        if args.format == "markdown":
            sys.stdout.write(_render_cases_markdown(pid, list(res.get("cases") or [])))
            return 0
        emit(res)
        return 0

    if action == "show":
        qs = f"?occurrence_limit={int(args.occurrence_limit)}"
        res = client.request("GET", f"/v1/projects/{_q(pid)}/test-failures/{_q(args.case_id)}{qs}")
        emit(res)
        return 0

    if action == "note":
        status = "resolved" if args.resolve else ("open" if args.reopen else None)
        if args.note is None and status is None:
            raise ValidationError("provide --note and/or --resolve/--reopen")
        body: dict[str, Any] = {}
        if args.note is not None:
            body["note"] = args.note
        if status is not None:
            body["status"] = status
        if args.resolved_run_id:
            body["resolved_run_id"] = args.resolved_run_id
        if args.resolved_commit_sha:
            body["resolved_commit_sha"] = args.resolved_commit_sha
        res = client.request("POST", f"/v1/projects/{_q(pid)}/test-failures/{_q(args.case_id)}/note", body)
        emit(res)
        return 0

    if action == "rerun":
        body = {}
        if args.case_ids:
            body["case_ids"] = list(args.case_ids)
        if args.nodeids:
            body["nodeids"] = list(args.nodeids)
        for key in ("run_id", "task_id", "lane", "commit_sha", "base_sha", "aggregate_key"):
            val = getattr(args, key, None)
            if val is not None:
                body[key] = val
        res = client.request("POST", f"/v1/projects/{_q(pid)}/test-failures/rerun", body)
        if not args.wait:
            emit(res)
            return 0
        op_id = str((res.get("operation") or {}).get("operation_id") or "")
        observed, timed_out = _wait_for_operation(client, pid, op_id, args.timeout)
        combined = {**res, "operation": observed.get("operation", res.get("operation")), "wait_timed_out": timed_out}
        emit(combined)
        if timed_out:
            return 5
        state = str((combined.get("operation") or {}).get("state") or "")
        if state == "succeeded":
            return 0
        if state == "uncertain":
            return 6
        return 1

    raise ValidationError(f"unknown failures action: {action}")
