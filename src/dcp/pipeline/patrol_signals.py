"""Read-only historical evidence for Compound, outside the live board scan."""
from collections import defaultdict
from itertools import combinations
import json
from typing import Any

from ..core.db import StateDB
from ..core.errors import NotFoundError, ValidationError
from .verification_summary import unpack_summary
from ..core.schema import sha256_json


def _lane_results(summary: dict[str, Any]) -> list[dict[str, Any]]:
    raw = summary.get("lanes") or summary.get("steps") or []
    if isinstance(raw, dict):
        raw = [dict(v, name=k) for k, v in raw.items() if isinstance(v, dict)]
    if not isinstance(raw, list):
        return []
    return [
        lane if isinstance(lane, dict) else {"name": lane}
        for lane in raw
        if isinstance(lane, (dict, str))
    ]


def _wiring_failed(record: Any) -> bool:
    if not isinstance(record, dict):
        return False
    guard = record.get("wiring_guard")
    return (
        record.get("wiring_check_failed") is True
        or guard == "failed"
        or (
            isinstance(guard, dict)
            and (
                guard.get("failed") is True
                or guard.get("ok") is False
                or guard.get("passed") is False
                or guard.get("status") == "failed"
            )
        )
        or any(
            step.get("name") == "wiring_guard" and (step.get("passed") is False or step.get("status") == "failed")
            for step in _lane_results(record)
        )
    )


def extract_historical_patterns(db: StateDB, project_id: str, *, limit: int = 500, min_count: int = 2,
                                include_sources: bool = False, pair_path_limit: int | None = None) -> dict:
    """Count distinct delivered commits, task co-occurrences and failed verification runs."""
    if limit < 1 or min_count < 2:
        raise ValueError("limit must be positive and min_count must be at least two")
    commit_files = defaultdict(set)
    task_commits = defaultdict(set)
    failures = defaultdict(dict)

    def record_check(summary, identity, aggregate):
        if not _wiring_failed(summary):
            return
        guard = summary.get("wiring_guard")
        signature = (guard.get("rule") or guard.get("check")) if isinstance(guard, dict) else None
        pattern = signature if isinstance(signature, str) and signature else "wiring_check_failed"
        failures[pattern][identity] = aggregate

    with db.read() as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN")
        for row in conn.execute(
            "SELECT payload_inline, payload_cas_sha256, aggregate_key FROM operations "
            "WHERE project_id=? AND kind='deliver' AND state='succeeded' "
            "ORDER BY updated_at DESC, operation_id LIMIT ?", (project_id, limit),
        ):
            payload = db.unpack_json(row["payload_inline"], row["payload_cas_sha256"]) or {}
            head = payload.get("commit_sha")
            files = payload.get("changed_files")
            if not head or payload.get("changed_files_verified") is not True or not isinstance(files, list):
                continue
            commit_files[head].update(f for f in files if isinstance(f, str) and f)
            tid = payload.get("task_id") or row["aggregate_key"].removeprefix("task:")
            if payload.get("task_id") or row["aggregate_key"].startswith("task:"):
                task_commits[tid].add(head)
        for row in conn.execute(
            "SELECT run_id, aggregate_key, summary_json FROM verification_runs WHERE project_id=? "
            "ORDER BY updated_at DESC, run_id LIMIT ?", (project_id, limit),
        ):
            raw = row["summary_json"] or "{}"
            try:
                summary = unpack_summary(raw, db.cas)
            except (NotFoundError, ValidationError, OSError):
                summary = json.loads(raw)
            record_check(summary, row["run_id"], row["aggregate_key"])
        # A wiring check may also be recorded by the delivery gate or independent acceptance.
        for row in conn.execute(
            "SELECT operation_id,aggregate_key,result_inline,result_cas_sha256 FROM operations "
            "WHERE project_id=? AND kind='deliver' AND state IN ('failed','succeeded') "
            "ORDER BY updated_at DESC, operation_id LIMIT ?", (project_id, limit),
        ):
            result = db.unpack_json(row["result_inline"], row["result_cas_sha256"]) or {}
            if isinstance(result, dict):
                identity = result.get("run_id") or f"operation:{row['operation_id']}"
                record_check(result, identity, row["aggregate_key"])
        for row in conn.execute("""
            SELECT task_id, json_extract(context_json, '$.last_acceptance_review.wiring_guard',
                       '$.last_acceptance_review.wiring_check_failed', '$.last_acceptance_review.review_fingerprint')
            FROM tasks WHERE project_id=? AND json_type(context_json, '$.last_acceptance_review')='object'
            ORDER BY updated_at DESC, task_id LIMIT ?""", (project_id, limit)):
            tid, fields = row
            guard, failed, fingerprint = json.loads(fields)
            record_check({"wiring_guard": guard, "wiring_check_failed": failed is True or failed == 1},
                         f"acceptance:{tid}:{fingerprint or ''}", f"task:{tid}")

    file_heads = defaultdict(set)
    file_tasks = defaultdict(set)
    for head, files in commit_files.items():
        for path in files:
            file_heads[path].add(head)
    for tid, heads in task_commits.items():
        for path in set().union(*(commit_files[head] for head in heads)):
            file_tasks[path].add(tid)
    frequent = {path for path, tids in file_tasks.items() if len(tids) >= min_count}
    if pair_path_limit is not None:
        if pair_path_limit < 2:
            raise ValueError("pair_path_limit must be at least two")
        frequent = set(sorted(frequent, key=lambda path: (-len(file_tasks[path]), path))[:pair_path_limit])
    pair_tasks = defaultdict(set)
    for tid, heads in task_commits.items():
        for head in heads:
            for pair in combinations(sorted(commit_files[head] & frequent), 2):
                pair_tasks[pair].add(tid)

    churn, coupled, wiring = [], [], []
    for path, heads in file_heads.items():
        if len(heads) >= min_count:
            item = {"path": path, "commit_count": len(heads)}
            if include_sources:
                commits = sorted(heads)
                item.update(task_ids=sorted(file_tasks[path]), commit_ids=commits, source_version=sha256_json(commits))
            churn.append(item)
    for pair, tids in pair_tasks.items():
        if len(tids) >= min_count:
            item = {"files": list(pair), "task_count": len(tids)}
            if include_sources:
                item["task_ids"] = sorted(tids)
            coupled.append(item)
    for pattern, runs in sorted(failures.items()):
        if len(runs) >= min_count:
            keys = sorted(set(runs.values()))
            item = {"pattern": pattern, "aggregate_keys": keys, "run_ids": sorted(runs), "count": len(runs)}
            if include_sources:
                item["task_ids"] = [key[5:] for key in keys if key.startswith("task:")]
            wiring.append(item)
    return {
        "high_churn_files": sorted(churn, key=lambda row: (-row["commit_count"], row["path"])),
        "coupled_files": sorted(coupled, key=lambda row: (-row["task_count"], row["files"])),
        "recurring_wiring_failures": wiring,
    }
