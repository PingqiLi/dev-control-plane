from __future__ import annotations

import hashlib
import logging
import re
from typing import Any

from dcp.core import ConflictError, UnavailableError, NotFoundError, TaskBoard, TaskRecord, TaskSpec, ValidationError
from dcp.core.review_policy import review_post_land_cfg
from dcp.core.schema import check_safe_relpath
from dcp.core.tasks import MAX_TASK_LABELS, compute_path_cluster, evaluate_task_completion
from dcp.executors import acceptance_batch_policy, merge_batch_verdicts
from dcp.executors.acceptance_reviewer import (
    blocking_finding_reason,
    closed_finding_ids,
    finding_fingerprint,
    is_scope_locked,
    scope_lock_proposal,
)
from dcp.pipeline.goal_catalog import catalog_write
from dcp.pipeline.milestone_views import evaluate_task_acceptance_rule
from dcp.pipeline.review_paths import receipt_identity
from dcp.server.services.acceptance_snapshots import review_inputs
from dcp.server.services.task_decisions import submit_decision
from dcp.server.services.task_workflow import project_prefix_rules, transaction_tasks


class VerdictConflict(ConflictError):
    def __init__(self, receipt):
        self.receipt = receipt
        super().__init__(receipt["message"])


class VerdictUnavailable(UnavailableError):
    def __init__(self, receipt):
        self.receipt = receipt
        super().__init__(receipt.get("message", receipt["error"]))
_MAX_AUTO_ENQUEUE_PROPOSALS_PER_BATCH = 3
_AUTO_ENQUEUE_SEVERITY_PRIORITY: dict[str, int] = {"P0": 10, "P1": 30}
_SETTLEMENT_RECEIPT_NS = "acceptance_settlement"
_SETTLEMENT_RECEIPT_TTL_SEC = 7 * 86400.0


def matches_settlement_receipt(
    rec: dict[str, Any],
    *,
    input_fp: str,
    has_caller_snap: bool,
    head_sha: str,
    cur_desc_sha: str | None,
    cur_body_sha: str | None,
    cur_ac_sha: str,
    verdict: str,
) -> bool:
    if rec.get("input_fingerprint") == input_fp or rec.get("review_fingerprint") == input_fp:
        return True
    if has_caller_snap:
        return False
    # Without caller-supplied snapshot on retry, an already-accepted task may have fewer unaccepted
    # goal nodes post-award; match on pre-award immutable task coordinates + verdict.
    settlement = rec.get("settlement") if isinstance(rec.get("settlement"), dict) else {}
    if settlement.get("action") in ("accepted", "partially_accepted_pending_new_bindings", "auto_accepted_and_split_followup"):
        return (
            str(rec.get("commit_sha") or "") == head_sha
            and rec.get("description_cas_sha256") == cur_desc_sha
            and rec.get("issue_body_cas_sha256") == cur_body_sha
            and rec.get("acceptance_sha256") == cur_ac_sha
            and str(rec.get("verdict") or "").lower() == verdict
        )
    return False


def save_settlement_receipt(
    app,
    pid: str,
    run_id: str,
    *,
    new_tasks: dict[str, dict[str, Any]],
    summary_kv: dict[str, Any],
    ts: float,
) -> None:
    receipt_key = f"run:{run_id}"
    for _ in range(3):
        cur_kv = app.db.kv_get(pid, _SETTLEMENT_RECEIPT_NS, receipt_key)
        expected_ver = cur_kv[0] if cur_kv is not None else 0
        cur_val = cur_kv[1] if (cur_kv is not None and isinstance(cur_kv[1], dict)) else {}
        merged_tasks = dict(cur_val.get("tasks") or {}) if isinstance(cur_val.get("tasks"), dict) else {}
        merged_tasks.update(new_tasks)
        payload = {
            "run_id": run_id,
            "applied_at": ts,
            "tasks": merged_tasks,
            "summary": summary_kv,
        }
        try:
            app.db.kv_cas_put(
                pid,
                _SETTLEMENT_RECEIPT_NS,
                receipt_key,
                payload,
                expected_version=expected_ver,
                now=ts,
            )
            break
        except ConflictError:
            continue
    else:
        raise ConflictError(f"concurrent settlement receipt update for run {run_id}")
    cutoff = ts - _SETTLEMENT_RECEIPT_TTL_SEC
    with app.db.write() as conn:
        conn.execute(
            "DELETE FROM kv_state WHERE project_id = ? AND namespace = ? AND updated_at < ?",
            (pid, _SETTLEMENT_RECEIPT_NS, cutoff),
        )


def completed_split(task: TaskRecord, input_fp: str) -> dict[str, Any] | None:
    """Recover a locally committed split if its run receipt has not yet been published."""
    review = task.context.get("last_acceptance_review") or {}
    summary = task.context.get("completion_summary") or {}
    if (task.state == "done" and review.get("auto_split_input") == input_fp
            and summary.get("accepted_via") == "rework_arbitration_split_followup"):
        return {
            "action": "auto_accepted_and_split_followup",
            "reject_count": task.context["review_reject_count"],
            "blocker_count": 0,
            "major_count": review["major_count"],
            "followup_task_id": summary.get("split_followup_task_id"),
        }
    return None


def apply_auto_split(
    app, pid: str, tid: str, findings: list[dict], rej_count: int, major_count: int,
    run_id: str, input_fp: str,
) -> dict[str, Any]:
    body = {
        "note": f"自动止损收敛：连续 {rej_count} 次复审已无 Blocker，"
                f"自动通过主单并将剩余 {len(findings)} 项非阻塞问题拆入 P2 follow-up",
        "findings": findings,
        "automatic_split": True,
    }
    for attempt in range(2):
        try:
            result = submit_decision(app,
                pid, tid, body, authorized_action="accept_and_split_followup", require_operator=lambda: None,
            )
        except Exception as exc:
            receipt = app.db.kv_get(pid, _SETTLEMENT_RECEIPT_NS, f"run:{run_id}") if run_id else None
            record = receipt[1].get("tasks", {}).get(tid, {}) if receipt else {}
            if record.get("input_fingerprint") == input_fp and record.get("settlement"):
                return record["settlement"]
            current = app.tasks.get(pid, tid)
            completed = completed_split(current, input_fp)
            if completed:
                return completed
            pending = current.context.get("pending_split_settlement") or {}
            if not attempt and pending.get("award_complete"):
                continue  # The split handler checks the decision hash and reuses its award receipt.
            raise VerdictUnavailable({"error": "split_settlement_pending", "retryable": True, "message": str(exc)})
        return {
            "action": "auto_accepted_and_split_followup", "reject_count": rej_count,
            "blocker_count": 0, "major_count": major_count,
            "followup_task_id": (result.get("followup_task") or {}).get("task_id"),
        }


def check_merged_scope(tid: str, res: dict, meta: dict, threshold: float, proposals: list) -> None:
    if res.get("verdict") not in ("pass", "reject"):
        return
    if not is_scope_locked(meta):
        if res["verdict"] == "reject" and (meta.get("review_profile_spec") or meta.get("review_profile") == "artifact_integrity"):
            run = {"ok": True, "payload": {"results": [{**res, "task_id": tid}]}}
            merged = merge_batch_verdicts([run], task_ids=[tid], task_review_meta={tid: meta},
                                          min_reject_confidence=threshold)
            res.update(merged["results"][tid])
            proposals.extend(merged["out_of_scope_proposals"])
        return
    checks = res.get("locked_finding_statuses")
    if res["verdict"] == "reject" and res.get("findings"):
        blocking = []
        for f in res["findings"]:
            if blocking_finding_reason(f, meta, threshold, checks):
                blocking.append(f)
            else:
                report = {**f, "finding_id": f.get("finding_id") or finding_fingerprint(f)}
                proposals.append(scope_lock_proposal(tid, report))
                res.setdefault("scope_lock_downgraded_findings", []).append(report)
        res.update(
            findings=blocking,
            blocking_finding_ids=[f.get("finding_id") or finding_fingerprint(f) for f in blocking],
            blocker_count=sum(f["severity"] == "blocker" for f in blocking),
            major_count=sum(f["severity"] == "major" for f in blocking),
        )
        if not blocking:
            res["verdict"] = "pass"
    if res["verdict"] == "pass" and (checks is not None or meta["locked_rework_version"]):
        closed = closed_finding_ids(checks or [])
        if any(f["finding_id"] not in closed for f in meta["locked_rework_findings"]):
            res.update(verdict="needs_human", infra_retryable=True)
            res.setdefault("summaries", []).append("裁判尚未核销冻结项，等待重新核查")


def check_rework_snapshot(app, before: TaskRecord, current: TaskRecord) -> None:
    # Settling a sibling may refresh goal alignment without changing this review.
    keys = ("review_reject_count", "locked_rework_findings", "locked_rework_version", "spec_rev",
            "review_feedback", "last_acceptance_review", "prior_review_sha")
    if (current.state != before.state
            or receipt_identity(before.to_dict()) != receipt_identity(current.to_dict())
            or review_inputs(before, {})[0] != review_inputs(current, {})[0]
            or any(before.context.get(k) != current.context.get(k) for k in keys)):
        raise ConflictError(f"task {before.task_id} changed during review")


def truncate_proposal(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    prefix = text[:limit]
    sentences = list(re.finditer(r"[。！？]|[.!?](?=\s)|\n", text[:limit + 1]))
    if sentences and sentences[-1].end() <= limit:
        return prefix[:sentences[-1].end()].strip() or prefix
    if not prefix[-1].isspace() and not text[limit].isspace():
        words = prefix.rsplit(None, 1)
        if len(words) == 2:
            return words[0]
    return prefix.rstrip()
_PROPOSAL_QUOTES_RE = re.compile(r"[`\"'“”‘’]+")
_PROPOSAL_BRACKET_PREFIX_RE = re.compile(
    r"^(?:\s*[\[\(【（]\s*[^\]\)】）]{1,24}\s*[\]\)】）]\s*[:：\-—]?\s*)+"
)
_PROPOSAL_VERB_PREFIX_RE = re.compile(
    r"^(?:"
    r"(?:修复|修正|解决|处理|消除|清理|完善|补齐|补充|优化|重构|移除|删除|避免|防止|排查|改进|更新|调整)\s*[:：\-—]?\s*"
    r"|(?:fix|resolve|address|handle|remove|clean\s*up|refactor|prevent|avoid|guard|add|update|improve|enforce|ensure)\b\s*[:：\-—]?\s*"
    r")",
    re.IGNORECASE,
)
_PROPOSAL_TRAILING_PUNCT_RE = re.compile(r"[\s。！？.!?;；,，:：·•—–\-]+$")
_PROPOSAL_WS_RE = re.compile(r"\s+")
_PROPOSAL_CJK_WS_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+|\s+(?=[\u4e00-\u9fff])")


def proposal_dedup_key(title: str) -> str:
    """Canonicalize an out-of-scope proposal title for idempotent deduplication.

    Strips leading severity/tag brackets, common Chinese/English action verbs
    (e.g. ``修复`` / ``Fix``), quotes/backticks, trailing punctuation, and
    inconsistent whitespace around CJK characters so near-duplicate titles
    from different reviewers collapse to the same key.
    """
    base = _PROPOSAL_QUOTES_RE.sub(" ", str(title or "").strip().casefold())
    base = _PROPOSAL_WS_RE.sub(" ", base).strip()
    base = _PROPOSAL_TRAILING_PUNCT_RE.sub("", base).strip()
    if not base:
        return ""
    cur = base
    for _ in range(4):
        nxt = _PROPOSAL_BRACKET_PREFIX_RE.sub("", cur).strip()
        nxt = _PROPOSAL_VERB_PREFIX_RE.sub("", nxt).strip()
        if nxt == cur:
            break
        cur = nxt
    cur = _PROPOSAL_TRAILING_PUNCT_RE.sub("", cur).strip()
    chosen = cur or base
    chosen = _PROPOSAL_WS_RE.sub(" ", chosen).strip()
    chosen = _PROPOSAL_CJK_WS_RE.sub("", chosen)
    return chosen or base


def proposal_paths(prop: dict[str, Any]) -> tuple[str, ...]:
    files = prop.get("files")
    paths = {}
    for raw in [*(files if isinstance(files, list) else ()), prop.get("location"), prop.get("file")]:
        if not isinstance(raw, str):
            continue
        path = raw.strip().strip("`'\"").replace("\\", "/")
        path = re.sub(r"(?::\d+(?::\d+)?(?:-\d+)?|#L\d+(?:-L?\d+)?|\s+\(L\d+(?:-L?\d+)?\))$", "", path)
        path = path.strip("`'\"")
        if re.match(r"^[A-Za-z]:/", path):
            continue
        try:
            path = check_safe_relpath(path, "proposal path")
        except ValidationError:
            continue
        if path != "." and not path.startswith("-"):
            paths[path] = None
    return tuple(paths)


def catalog_only_proposal(catalog_path: str, paths: tuple[str, ...], text: str) -> bool:
    if not catalog_path:
        return False
    if paths:
        return all(p == catalog_path for p in paths)
    # A prose-only proposal may name another file, including a root-level filename.
    target = re.compile(r"(?<![\w./-])(?:\.?/)?" + re.escape(catalog_path) + r"(?![\w/-]|\.\w)", re.ASCII)
    remaining, count = target.subn(" ", text)
    return bool(count) and not re.search(r"[\w.-]+/[\w./-]+|\b[\w-]+\.[a-zA-Z]\w*\b", remaining, re.ASCII)


def auto_enqueue_acceptance_proposals(
    app, pid: str, incoming: list[Any], *, now: float, reviewed_ids: tuple[str, ...] = ()
) -> list[str]:
    """Auto-enqueue high-severity (P0/P1) out-of-scope findings directly into the unified task queue."""
    if not incoming:
        return []
    # Serialize title deduplication with bucket lookup, append and creation across review runs.
    with app.db.write() as conn:
        return enqueue_proposals(app, pid, incoming, now, reviewed_ids, transaction_tasks(app, conn))


def enqueue_proposals(
    app, pid: str, incoming: list[Any], now: float, reviewed_ids: tuple[str, ...], board: TaskBoard,
) -> list[str]:
    proj = app.projects.get(pid)
    acc_cfg = review_post_land_cfg(proj.spec.config)
    cat_path = str((proj.spec.config.get("goal_catalog") or {}).get("repo_relpath") or "").strip().lstrip("/")
    policy = acceptance_batch_policy(proj.spec.config)
    inherit_prefixes = tuple(
        str(pref).strip().lower()
        for pref in (policy.get("inherit_label_prefixes") or ())
        if isinstance(pref, str) and str(pref).strip()
    )
    categories = {
        str(rule.get("label") or "").strip().casefold()
        for rule in project_prefix_rules(app, pid)
        if str(rule.get("label") or "").strip()
    }
    existing_keys: set[str] = set()
    for existing in board.list_tasks(pid):
        ex_ctx = existing.context if isinstance(existing.context, dict) else {}
        if existing.task_id.startswith("review-") or ex_ctx.get("source") == "acceptance_proposal":
            ex_key = proposal_dedup_key(existing.title)
            if ex_key:
                existing_keys.add(ex_key)
        for merged in ex_ctx.get("merged_sources") or ():
            if isinstance(merged, dict) and merged.get("title"):
                existing_keys.add(proposal_dedup_key(merged["title"]))
    enqueued: list[str] = []
    seen_ids: set[str] = set()
    seen_keys: set[str] = set()
    for prop in incoming:
        if len(enqueued) >= _MAX_AUTO_ENQUEUE_PROPOSALS_PER_BATCH:
            break
        if not isinstance(prop, dict):
            continue
        sev = str(prop.get("severity") or "").strip().upper()
        prio = _AUTO_ENQUEUE_SEVERITY_PRIORITY.get(sev)
        if prio is None:
            # Only P0/P1 real defects enter the queue; P2/nits remain in the review report only.
            continue
        title = truncate_proposal(str(prop.get("title") or "").strip(), 300)
        if not title:
            continue
        dedup_key = proposal_dedup_key(title) or title.casefold()
        if dedup_key in seen_keys or dedup_key in existing_keys:
            continue
        paths = proposal_paths(prop)
        if catalog_only_proposal(cat_path, paths, f"{prop.get('title') or ''}\n{prop.get('detail') or ''}"):
            continue
        slug = hashlib.sha256(dedup_key.encode("utf-8")).hexdigest()[:10]
        task_id = f"review-{slug}"
        if task_id in seen_ids:
            continue
        source_id = prop.get("source_task_id")
        if source_id is not None and source_id not in reviewed_ids:
            logging.getLogger(__name__).warning("Ignoring proposal with unreviewed source_task_id %r", source_id)
            continue
        seen_ids.add(task_id)
        seen_keys.add(dedup_key)
        detail = truncate_proposal(str(prop.get("detail") or "").strip(), 4000)
        source = str(prop.get("source") or "reviewer").strip()[:120]
        labels = ["review:out-of-scope"]
        source_ids = (source_id,) if isinstance(source_id, str) and source_id else reviewed_ids
        for parent_id in source_ids:
            try:
                parent = board.get(pid, parent_id)
            except NotFoundError:
                continue
            for label in parent.context.get("labels", ()):
                if not isinstance(label, str):
                    continue
                norm_label = label.strip().casefold()
                if not norm_label:
                    continue
                matches_prefix = any(
                    norm_label.startswith(pref) and (not pref.endswith(":") or norm_label[len(pref) :].strip())
                    for pref in inherit_prefixes
                )
                if label not in labels and (norm_label in categories or matches_prefix):
                    labels.append(label)
        bucket_ctx = {}
        clusters = sorted({compute_path_cluster(p) for p in paths})
        if acc_cfg.get("consolidate_proposals", True) and len(clusters) == 1:
            bucket_key = f"proposal:{sev}:{clusters[0]}"
            meta = {"dedup_key": dedup_key, "title": title, "severity": sev}
            appended = board.append_to_open_bucket(
                pid, bucket_key=bucket_key, new_paths=paths,
                new_acceptance=(truncate_proposal(detail or title, 220),),
                append_description=f"### [{sev}] {title}\n{detail}".strip(), priority=prio,
                add_labels=labels[:MAX_TASK_LABELS], source_meta={**meta, "source_task_id": source_id}, now=now,
            )
            if appended is not None:
                if appended.task_id not in enqueued:
                    enqueued.append(appended.task_id)
                continue
            if len(paths) <= 8:
                bucket_ctx = {"consolidation_open": True, "consolidation_bucket": bucket_key, "merged_sources": [meta]}
        spec = TaskSpec(
            task_id=task_id,
            title=title,
            priority=prio,
            owned_paths=paths,
            acceptance=(truncate_proposal(detail, 220),) if detail else (),
            description=detail,
            labels=tuple(labels[:MAX_TASK_LABELS]),
            context={
                "source": "acceptance_proposal",
                "severity": sev,
                "proposal_source": source,
                **bucket_ctx,
                **({"source_task_id": source_id} if source_id else {}),
            },
        )
        try:
            board.add_task(pid, spec, now=now)
            enqueued.append(task_id)
            existing_keys.add(dedup_key)
        except ConflictError:
            # Already exists in any state (ready/claimed/done/blocked) — idempotent skip.
            existing_keys.add(dedup_key)
            continue
    return enqueued


def synthesize_in_progress_kv(
    active_runs: dict[str, dict[str, Any]],
    *,
    idle_run_id: str = "",
    ts: float,
) -> dict[str, Any]:
    """Serialize task-scoped `active_runs` while keeping 100% backward-compatible top-level fields."""
    if not active_runs:
        return {"status": "idle", "run_id": idle_run_id, "finished_at": ts, "updated_at": ts}
    ordered = sorted(
        active_runs.values(),
        key=lambda r: (float(r.get("started_at") or 0.0), str(r.get("run_id") or "")),
    )
    primary = ordered[0]
    union_tids: list[str] = []
    seen_tids: set[str] = set()
    merged_snaps: dict[str, Any] = {}
    merged_routing: dict[str, Any] = {}
    min_started = min(float(r.get("started_at") or ts) for r in ordered)
    max_expires = max(float(r.get("expires_at") or 0.0) for r in ordered)
    for r in ordered:
        for tid in r.get("task_ids") or []:
            if tid not in seen_tids:
                seen_tids.add(tid)
                union_tids.append(tid)
        if isinstance(r.get("reviewed_snapshots"), dict):
            merged_snaps.update(r["reviewed_snapshots"])
        if isinstance(r.get("routing"), dict):
            merged_routing.update(r["routing"])
    return {
        "status": "running",
        "run_id": str(primary.get("run_id") or ""),
        "task_ids": union_tids,
        "reviewed_snapshots": merged_snaps,
        "routing": merged_routing,
        "runner": str(primary.get("runner") or ""),
        "started_at": min_started,
        "expires_at": max_expires,
        "updated_at": ts,
        "active_runs": {str(r["run_id"]): r for r in ordered},
    }


def complete_reviewed_task(app, pid, tid, review, award, *, sync_github, sync_explicit, now, scope=None):
    with catalog_write(app.projects, pid) as (conn, snapshot):
        task = app.tasks.get(pid, tid, conn=conn)
        if task.state == "done":
            return task, []
        if task.state != "awaiting_acceptance" or task.context.get("last_acceptance_review") != review:
            return task, ["review_changed"]
        if scope and scope["review_path_evidence"]["receipt_sha256"] != receipt_identity(task.to_dict()):
            return task, ["review_changed"]
        resolver = snapshot.resolver(app.plugins)

        def resolve(conn, board, spec, live):
            # The batch reconstructed truncated receipts outside this transaction.
            def rule(project, record):
                return evaluate_task_acceptance_rule(project, {**record.to_dict(), **(scope or {})})
            return resolver(conn, board, spec, live, rule_evaluator=rule)

        decision = evaluate_task_completion(conn, app.tasks, pid, tid, resolve=resolve)
        if decision.blockers:
            return task, decision.blockers
        summary = task.context.get("completion_summary") or {}
        task, _ = app.tasks.complete_task(
            pid, tid, summary={
                **{k: summary[k] for k in ("changed_files", "changed_files_complete", "base_sha", "path_operation_id")
                   if k in summary},
                **({"commit_sha": review["commit_sha"]} if review["commit_sha"] else {}),
                "independent_review": review, "award": award,
            },
            queue_github_close=True if sync_github else None, github_sync_explicit=sync_explicit,
            now=now, conn=conn,
        )
        return task, []
