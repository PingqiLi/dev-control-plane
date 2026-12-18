"""Deterministic board health. Scanning never changes a task or starts a reviewer."""
from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass
import json
import shlex
import time
from urllib.parse import quote, urlencode

from ..core.acceptance_runs import completion_alignment, review_queue_packet, reviewing_task_ids
from ..core.db import StateDB
from ..core.errors import ValidationError
from ..core.projects import ProjectSpec, is_patrol_enabled
from ..core.review_policy import resolve_pre_land, resolve_review_profile_and_spec, review_post_land_cfg
from ..core.schema import sha256_json
from ..core.tasks.fsm import is_active_external_blocker, is_claim_holding_task
from ..core.tasks.models import (
    has_active_delivery_fence, is_shared_non_exclusive_path,
    remaining_claim_paths, resolve_shared_non_exclusive_paths,
)
from ..core.tasks.typed_dependencies import build_goal_graph_index, diagnose_milestone_views
from ..executors.acceptance_reviewer import evaluate_batch_trigger
from .goal_catalog import (
    catalog_bound_task_ids, compute_goal_alignment, is_task_orphaned_gate,
    load_project_goal_catalog, resolve_goal_catalog_track_policy,
)
from .milestone_views import parse_milestone_views
from .patrol_signals import extract_historical_patterns as extract_historical_patterns

PATROL_SCHEDULE_ID = "patrol"
PATROL_AGGREGATE_KEY = "schedule:patrol"
PATROL_ALLOWED_SCHEDULE_PAYLOAD_KEYS = frozenset({
    "window_hours", "timezone_offset_hours", "idle_only", "min_idle_seconds", "check_global_idle",
})


@dataclass
class _Task:
    task_id: str
    state: str
    priority: int
    depends_on: list[str]
    owned_paths: list[str]
    owner_thread: str | None
    claim_token: str | None
    claim_lease_until: float | None
    defer_until: float | None
    updated_at: float
    blocked_reason: str | None
    context: dict


def _active_tasks(conn, pid):
    # Project operational fields only. Contract text is needed solely to match a
    # fingerprint on an awaiting task, never for scanning the dependency graph.
    rows = conn.execute("""
        SELECT task_id, state, priority, depends_on_json, owned_paths_json, owner_thread,
               claim_token, claim_lease_until, defer_until, updated_at, blocked_reason,
               json_extract(context_json, '$.labels', '$.issue_number', '$.released_claim_paths',
                   '$.pre_escalation_snapshot.preserve_claim', '$.delivery_fence',
                   '$.merged_pending_settlement', '$.pending_split_settlement',
                   '$.consolidated_into', '$.block_kind') AS fields,
               CASE WHEN state='awaiting_acceptance' THEN json_extract(context_json,
                   '$.awaiting_acceptance_since', '$.evidence_wait', '$.acceptance_infra_backoff',
                   '$.last_acceptance_review.at', '$.last_acceptance_review.verdict',
                   '$.last_acceptance_review.infra_retryable', '$.last_acceptance_review.commit_sha',
                   '$.last_acceptance_review.review_fingerprint', '$.last_acceptance_review.node_target_hashes',
                   '$.completion_summary.commit_sha', '$.recent_commits[0].commit_sha',
                   '$.description_cas_sha256', '$.issue_body_cas_sha256', '$.exploratory_acceptance',
                   '$.goal_alignment.unaccepted_items', '$.consolidated_children') END AS queue_fields,
               CASE WHEN state='awaiting_acceptance' AND
                       (json_extract(context_json, '$.last_acceptance_review.review_fingerprint') IS NOT NULL
                        OR json_extract(context_json, '$.acceptance_infra_backoff.review_fingerprint') IS NOT NULL)
                    THEN acceptance_json END AS acceptance,
               CASE WHEN state='awaiting_acceptance' AND
                       coalesce(json_extract(context_json, '$.completion_summary.changed_files_complete'),
                                json_array_length(context_json, '$.completion_summary.changed_files') != 64)
                    THEN json_extract(context_json, '$.completion_summary.changed_files') END AS files
        FROM tasks WHERE project_id=? AND state IN
            ('pending','ready','claimed','verifying','blocked','escalated','awaiting_acceptance')
        """, (pid,))
    result = {}
    for row in rows:
        (labels, issue, released, preserve, fence, merged, split, consolidated, block_kind) = json.loads(row["fields"])
        context = dict(labels=labels, issue_number=issue, released_claim_paths=released,
                       pre_escalation_snapshot={"preserve_claim": preserve}, delivery_fence=fence,
                       merged_pending_settlement=merged, pending_split_settlement=split,
                       consolidated_into=consolidated, block_kind=block_kind)
        if row["queue_fields"]:
            (since, wait, backoff, reviewed_at, verdict, retryable, reviewed_head, fingerprint,
             target_hashes, head, recent_head, description, issue_body, exploratory, items, children) = json.loads(row["queue_fields"])
            context.update(
                awaiting_acceptance_since=since, evidence_wait=wait, acceptance_infra_backoff=backoff,
                last_acceptance_review=dict(at=reviewed_at, verdict=verdict, infra_retryable=retryable,
                                            commit_sha=reviewed_head, review_fingerprint=fingerprint,
                                            node_target_hashes=target_hashes),
                completion_summary={"commit_sha": head or recent_head}, goal_alignment={"unaccepted_items": items},
                description_cas_sha256=description, issue_body_cas_sha256=issue_body, exploratory_acceptance=exploratory,
                consolidated_children=children, acceptance=json.loads(row["acceptance"]) if row["acceptance"] else (),
                delivered_files=json.loads(row["files"]) if row["files"] else (),
            )
        tid = row["task_id"]
        result[tid] = _Task(tid, row["state"], row["priority"], json.loads(row["depends_on_json"]),
                            json.loads(row["owned_paths_json"]), row["owner_thread"], row["claim_token"],
                            row["claim_lease_until"], row["defer_until"], row["updated_at"], row["blocked_reason"], context)
    return result


def _reachable(graph, root):
    seen = {root}
    todo = [root]
    while todo:
        for child in graph.get(todo.pop(), ()):
            if child not in seen:
                seen.add(child)
                todo.append(child)
    seen.remove(root)
    return seen


def _cycles(tasks, children):
    """Strongly connected components, iteratively to support long dependency chains."""
    visited, order = set(), []
    for root in tasks:
        stack = [(root, False)]
        while stack:
            tid, exiting = stack.pop()
            if exiting:
                order.append(tid)
            elif tid not in visited:
                visited.add(tid)
                stack.append((tid, True))
                stack.extend((d, False) for d in tasks[tid].depends_on if d in tasks and d not in visited)
    for root in reversed(order):
        if root not in visited:
            continue
        group, todo = [], [root]
        visited.remove(root)
        while todo:
            tid = todo.pop()
            group.append(tid)
            for child in children[tid]:
                if child in visited:
                    visited.remove(child)
                    todo.append(child)
        if len(group) > 1 or root in tasks[root].depends_on:
            yield sorted(group)


def _finding(pid, kind, subject, severity, title, summary, affected, blocker, count, action, **extra):
    return dict(finding_id=sha256_json([pid, kind, subject]), kind=kind, severity=severity,
                title=title, summary=summary, affected_task_ids=sorted(affected), blocker_task_id=blocker,
                downstream_blocked_count=count, remediation={"payload": {}, **action}, **extra)


def _details(pid, tid):
    return dict(action_type="open_task", label="打开任务", href=f"/ui/projects/{quote(pid, safe='')}?" + urlencode(dict(view="tasks", task=tid)))


def _dependencies(spec, tasks, resolved, catalog, alignments, now):
    pid = spec.project_id
    children, waiting = defaultdict(set), defaultdict(set)
    policy = resolve_goal_catalog_track_policy(spec.config)
    bound = catalog_bound_task_ids(catalog)
    check_gates = bool(catalog and catalog.all_nodes())
    for tid, task in tasks.items():
        bad = []
        for dep in task.depends_on:
            if dep in tasks:
                children[dep].add(tid)
                if task.state in ("pending", "blocked", "ready", "escalated"):
                    waiting[dep].add(tid)
            elif resolved.get(dep) != "done":
                bad.append(f"{dep}（已取消）" if dep in resolved else f"{dep}（缺失）")
        if bad:
            yield _finding(pid, "dependency_or_uncertain_block", ["deps", tid], "high", "依赖异常",
                           f"{tid} 依赖 " + "、".join(bad), [tid], None, 0, _details(pid, tid))
        if check_gates and is_task_orphaned_gate(
            task, alignment_entry=alignments.get(tid), bound_task_ids=bound,
            gate_scope_labels=policy["gate_scope_labels"], non_gate_labels=policy["non_gate_labels"],
        ):
            yield _finding(pid, "dependency_or_uncertain_block", ["gate", tid], "medium", "孤立 gate",
                           f"{tid} 未关联目标或其依赖链", [tid], None, 0, _details(pid, tid))
    for group in _cycles(tasks, children):
        yield _finding(pid, "dependency_or_uncertain_block", ["cycle", group], "high", "循环依赖",
                       "环中的任务：" + "、".join(group), group, None, 0, _details(pid, group[0]))
    for tid, task in tasks.items():
        if task.state not in ("blocked", "escalated") or not waiting[tid]:
            continue
        if task.state == "blocked" and not is_active_external_blocker(task, now=now):
            continue
        downstream = _reachable(waiting, tid)
        if downstream:
            goals = {item["id"] for affected in downstream | {tid}
                     for item in alignments.get(affected, {}).get("unaccepted_items", [])}
            yield _finding(pid, "critical_path_blocker", tid, "high", "关键路径受阻", f"{tid} 阻塞依赖链",
                           downstream, tid, len(downstream), _details(pid, tid), affected_goal_count=len(goals))


def _holds_claim(task):
    return is_claim_holding_task(task.state, task.context, owner_thread=task.owner_thread, claim_token=task.claim_token)


def _releasable_expired_claim(task, now):
    return (task.state in ("claimed", "verifying", "escalated") and task.claim_lease_until is not None
            and task.claim_lease_until <= now and _holds_claim(task)
            and not has_active_delivery_fence(task.context, now=now))


def _path_contention(spec, tasks, leases, resolved, now):
    if spec.config.get("tasks", {}).get("parallel_paths"):
        # Ready tasks can always start from a plan. Actual conflicts are
        # surfaced by explicit acquisition and the delivery operation.
        return
    patterns, protected = resolve_shared_non_exclusive_paths(spec.config)

    def shared(path):
        return is_shared_non_exclusive_path(path, shared_patterns=patterns, protected_paths=protected)

    holders = defaultdict(list)
    for task in tasks.values():
        if not _holds_claim(task) or _releasable_expired_claim(task, now):
            continue
        exclusive = {p.rstrip("/") or "." for p in leases.get(task.task_id, ())}
        for path in exclusive.union(remaining_claim_paths(task.owned_paths, task.context)):
            path = path.rstrip("/") or "."
            holders[path].append((task.task_id, path not in exclusive and shared(path)))

    paths = sorted(holders)
    conflicts = defaultdict(set)
    affected = defaultdict(set)
    for task in tasks.values():
        if (task.state != "ready" or task.priority > 40 or (task.defer_until or 0) > now
                or any(resolved.get(dep) != "done" for dep in task.depends_on)):
            continue
        for wanted in task.owned_paths:
            wanted = wanted.rstrip("/") or "."
            if wanted == ".":
                overlaps = paths
            else:
                # Look up parents directly, then visit only the sorted descendant range.
                parents = [".", wanted]
                parent = wanted
                while "/" in parent:
                    parent = parent.rsplit("/", 1)[0]
                    parents.append(parent)
                prefix = wanted + "/"
                overlaps = parents
                for index in range(bisect_left(paths, prefix), len(paths)):
                    if not paths[index].startswith(prefix):
                        break
                    overlaps.append(paths[index])
            requested_shared = shared(wanted)
            for path in overlaps:
                for holder, held_shared in holders.get(path, ()):
                    if not (requested_shared and held_shared):
                        conflicts[holder].add(path)
                        affected[holder].add(task.task_id)
    for holder, blocked in affected.items():
        owner = tasks[holder].owner_thread
        paths_text = "、".join(sorted(conflicts[holder]))
        msg = f"请协商释放 {paths_text}，以便推进 {', '.join(sorted(blocked))}"
        command = shlex.join(["dcp", "msg", "send", "--project", spec.project_id, "--to-task", holder,
                              "--kind", "request", "--body", msg])
        yield _finding(spec.project_id, "path_lock_contention", holder, "high", "高优先级任务等待路径锁",
                       f"{holder}（{owner}）占用 {paths_text}", blocked, holder, len(blocked),
                       dict(action_type="negotiate_paths", label="复制协商命令", cli_hint=command), owner_thread=owner)


def _lease_and_queue(spec, tasks, reviewing, requested, alignments, now):
    pid = spec.project_id
    policy = review_post_land_cfg(spec.config)
    routing = resolve_pre_land(spec.config)
    threshold = spec.config["patrol"].get("stale_acceptance_seconds", 1800)
    candidates = []
    wait_seconds = {}
    for tid, task in tasks.items():
        ctx = task.context
        if _releasable_expired_claim(task, now):
            yield _finding(pid, "expired_lease", tid, "medium", "领取租约已过期", f"{tid} 的领取租约已到期",
                           [tid], tid, 0, dict(action_type="release_expired", label="释放本项目过期租约",
                                               endpoint=f"/ui/api/projects/{quote(pid, safe='')}/patrol/release-expired"))
        if (task.state != "awaiting_acceptance" or tid in reviewing or policy.get("enabled") is False
                or (task.claim_lease_until is not None and task.claim_lease_until > now)):
            continue
        raw_wait = ctx["evidence_wait"]
        wait = raw_wait if isinstance(raw_wait, dict) else {}
        check_at = wait.get("earliest_check_at")
        if wait and check_at is None:
            continue
        since = max(ctx["awaiting_acceptance_since"] or task.updated_at, ctx["last_acceptance_review"]["at"] or 0, check_at or 0)
        if now - since <= threshold:
            continue
        profile, _ = resolve_review_profile_and_spec(routing, ctx["delivered_files"], task)
        if alignments and ctx.get("consolidated_children"):
            ctx = {**ctx, "goal_alignment": completion_alignment(task, tasks, alignments)}
        candidates.append(review_queue_packet(dict(task_id=tid, updated_at=task.updated_at, context=ctx,
                                                   acceptance=ctx["acceptance"], review_profile=profile)))
        wait_seconds[tid] = int(now - since)
    eligible = evaluate_batch_trigger(candidates, manual_task_ids=policy.get("manual_acceptance_tasks") or (), now=now)
    for tid in eligible["task_ids"]:
        command = shlex.join(["dcp", "acceptance", "review-batch", "--project", pid, "--tasks", tid, "--force"])
        updated = tasks[tid].updated_at
        already_requested = requested.get(tid) == updated
        yield _finding(pid, "stale_acceptance_queue", tid, "medium", "验收队列超时",
                       f"{tid} 已等待 {wait_seconds[tid]} 秒", [tid], None, 0,
                       dict(action_type="run_acceptance", label="已请求验收" if already_requested else "触发验收",
                            disabled=already_requested, cli_hint=command,
                            endpoint=f"/ui/api/projects/{quote(pid, safe='')}/acceptance/{quote(tid, safe='')}/request",
                            payload={"expected_updated_at": updated}))


def _uncertain_queue(db, conn, pid, tasks, now):
    queued_by_lock, queued_by_aggregate = defaultdict(set), defaultdict(set)
    operations = {}
    for row in conn.execute("""
        SELECT operation_id, state, aggregate_key, lock_key,
               json_extract(payload_inline, '$.task_id'), payload_cas_sha256
        FROM operations WHERE project_id=? AND (state='uncertain' OR (state='queued' AND available_at<=?))
        """, (pid, now)):
        op_id, state, aggregate, lock, tid, sha = row
        operations[op_id] = (state, aggregate, lock, tid, sha)
        if state == "queued":
            queued_by_aggregate[aggregate].add(op_id)
            if lock:
                queued_by_lock[lock].add(op_id)

    def task_id(op_id):
        _, aggregate, _, tid, sha = operations[op_id]
        if sha and not tid:
            tid = (db.unpack_json(None, sha) or {}).get("task_id")
        tid = tid or aggregate.removeprefix("task:")
        return tid if tid in tasks else None

    for op_id, (state, aggregate, lock, _, _) in operations.items():
        if state != "uncertain":
            continue
        waiting = queued_by_aggregate[aggregate] | queued_by_lock[lock]
        if waiting:
            blocker = task_id(op_id)
            affected = {tid for queued in waiting if (tid := task_id(queued))}
            yield _finding(pid, "dependency_or_uncertain_block", ["operation", op_id], "high", "操作等待核实",
                           f"{op_id} 未结算，{len(waiting)} 项操作正在排队", affected, blocker, len(affected),
                           dict(action_type="inspect_operation", label="核实操作",
                                href=f"/ui/projects/{quote(pid, safe='')}?view=inbox#operation-{quote(op_id, safe='')}"),
                           blocked_operation_ids=sorted(waiting))


def _typed_dependency_findings(spec: ProjectSpec, conn, active_tasks):
    """Emit additive read-only findings for broken typed links and unreachable goal contract references."""
    pid = spec.project_id
    views = parse_milestone_views(spec.config)
    has_typed = conn.execute(
        "SELECT 1 FROM tasks WHERE project_id=? AND state NOT IN ('done','cancelled') "
        "AND json_type(context_json, '$.dependency_links') = 'array' "
        "AND json_array_length(context_json, '$.dependency_links') > 0 LIMIT 1",
        (pid,),
    ).fetchone()
    if not views and not has_typed:
        return
    rows = conn.execute(
        "SELECT task_id, title, state, depends_on_json, acceptance_json, context_json "
        "FROM tasks WHERE project_id=?",
        (pid,),
    ).fetchall()
    diag_tasks = [
        {
            "task_id": r["task_id"],
            "title": r["title"],
            "state": r["state"],
            "depends_on": json.loads(r["depends_on_json"]),
            "acceptance": json.loads(r["acceptance_json"]),
            "context": json.loads(r["context_json"]),
        }
        for r in rows
    ]
    graph_index = build_goal_graph_index(diag_tasks)
    seen_broken: set[tuple[str, str, str]] = set()
    if has_typed:
        for broken in graph_index["broken_dependencies"]:
            if broken["kind"] == "start" or broken["severity"] != "high":
                continue
            key = (broken["task_id"], broken["target_task_id"], broken["issue"])
            if key in seen_broken:
                continue
            seen_broken.add(key)
            issue_zh = "已取消" if broken["issue"] == "cancelled_target" else "缺失"
            yield _finding(
                pid, "dependency_or_uncertain_block", ["typed_dep", *key], "high", "类型化依赖异常",
                f"{broken['task_id']} 的 {broken['kind']} 依赖 {broken['target_task_id']}（{issue_zh}）",
                [broken["task_id"]], None, 0, _details(pid, broken["task_id"]),
            )
        for group in graph_index["cycles"]["hard_cycles"]:
            group_set = set(group)
            uses_typed_edge = any(
                edge["kind"] != "start" and edge["hard"] and edge["task_id"] in group_set
                for tid in group
                for edge in graph_index["edges_by_task"].get(tid, ())
            )
            if uses_typed_edge and any(tid in active_tasks for tid in group):
                yield _finding(
                    pid, "dependency_or_uncertain_block", ["typed_cycle", group], "high", "类型化循环依赖",
                    "硬依赖环中的任务：" + "、".join(group),
                    group, None, 0, _details(pid, group[0]),
                )
    if not views:
        return
    diags_by_view_id = diagnose_milestone_views((), views, graph_index=graph_index)["by_view_id"]
    for view in views:
        v_diag = diags_by_view_id[view.id]
        missing_anchors = v_diag["closure"]["missing_anchor_ids"]
        if missing_anchors:
            yield _finding(
                pid, "dependency_or_uncertain_block", ["missing_anchor", view.id, missing_anchors], "high",
                "里程碑锚点缺失",
                f"里程碑 {view.id} 缺失锚点任务：" + "、".join(missing_anchors),
                missing_anchors, None, 0,
                dict(
                    action_type="open_settings",
                    label="检查里程碑配置",
                    href=f"/ui/projects/{quote(pid, safe='')}?view=settings",
                ),
            )
        for miss in v_diag["missing_links"]:
            sev = str(miss.get("severity") or "info")
            if sev not in ("high", "medium"):
                continue
            src, ref = miss["source_task_id"], miss["referenced_task_id"]
            if src not in active_tasks:
                continue
            if sev == "high":
                if miss.get("classification") == "cancelled_contract_reference":
                    summary = f"里程碑 {view.id} 中 {src} 的验收条件引用了已取消任务 {ref}"
                else:
                    summary = f"里程碑 {view.id} 中 {src} 的合同引用了 {ref}，但在目标依赖图上不可达"
                yield _finding(
                    pid, "dependency_or_uncertain_block", ["missing_link", view.id, src, ref], "high",
                    "目标合同引用不可达",
                    summary,
                    [src, ref], None, 0, _details(pid, src),
                )
            else:
                yield _finding(
                    pid, "dependency_or_uncertain_block", ["prose_ref", view.id, src, ref], "medium",
                    "正文引用待复查",
                    f"里程碑 {view.id} 中 {src} 的正文引用了视图外在途任务 {ref}（需复查是否为前置）",
                    [src, ref], None, 0, _details(pid, src),
                )


def board_health(db: StateDB, spec: ProjectSpec, *, now: float | None = None) -> dict:
    ts = time.time() if now is None else now
    pid = spec.project_id
    enabled = is_patrol_enabled(spec.config)
    snapshot = dict(project_id=pid, enabled=enabled, scanned_at=ts, findings=[])
    if not enabled:
        return snapshot
    with db.read() as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN")
        tasks = _active_tasks(conn, pid)
        refs = {d for t in tasks.values() for d in t.depends_on if d not in tasks}
        resolved = dict(conn.execute("SELECT task_id,state FROM tasks WHERE project_id=? AND task_id IN "
                                     "(SELECT value FROM json_each(?))", (pid, json.dumps(sorted(refs)))))
        leases = defaultdict(set)
        for tid, path in conn.execute("SELECT task_id,path_prefix FROM path_leases WHERE project_id=?", (pid,)):
            leases[tid].add(path)
        requested, reviewing = {}, set()
        if any(t.state == "awaiting_acceptance" for t in tasks.values()):
            reviewing = reviewing_task_ids(db, conn, pid, ts)
            pending = db.kv_get_in_tx(conn, pid, "acceptance_review", "requested")
            if pending:
                requested = pending[1]
        findings = list(_uncertain_queue(db, conn, pid, tasks, ts))
        findings.extend(_typed_dependency_findings(spec, conn, tasks))
    catalog = None
    if tasks and spec.config.get("goal_catalog"):
        try:
            catalog = load_project_goal_catalog(spec)
        except ValidationError:
            pass  # Unavailable goal bindings cannot prove a detached gate.
    alignments = compute_goal_alignment(catalog, list(tasks.values()))["task_alignment"] if catalog else {}
    findings.extend(_dependencies(spec, tasks, resolved, catalog, alignments, ts))
    findings.extend(_path_contention(spec, tasks, leases, resolved, ts))
    findings.extend(_lease_and_queue(spec, tasks, reviewing, requested, alignments, ts))
    snapshot["findings"] = sorted(findings, key=lambda f: (f["severity"] != "high", f["kind"], f["finding_id"]))
    return snapshot


def run_project_patrol(db: StateDB, spec: ProjectSpec, *, now: float | None = None) -> dict:
    snapshot = board_health(db, spec, now=now)
    if snapshot["enabled"]:
        packed = db.pack_json(snapshot)
        with db.write() as conn:
            last = conn.execute("SELECT updated_at FROM kv_state WHERE project_id=? AND namespace='patrol' AND key='health'",
                                (spec.project_id,)).fetchone()
            if last is None or last[0] <= snapshot["scanned_at"]:
                db.put_packed_kv_in_tx(conn, spec.project_id, "patrol", "health", packed, now=snapshot["scanned_at"])
    return snapshot


def index_patrol_findings_by_task(snapshot):
    by_task = defaultdict(list)
    for finding in (snapshot or {}).get("findings", []):
        for tid in set(finding["affected_task_ids"]) | {finding["blocker_task_id"]}:
            if tid:
                by_task[tid].append(finding)
    return by_task
