"""Project-agnostic batch independent acceptance reviewer & deterministic verdict merger.

Design principles:
- Zero hidden state: no author-model tracking; explicit reviewer profiles specify `cli`, `model`, `effort`.
- Supports native read-only non-interactive CLIs (`agy` for Claude/Gemini, `codex` for GPT) with strict JSON Schema output.
- Deterministic Python merger (fail-closed):
  - All reviewers PASS -> `pass`
  - Any reviewer REJECT -> `reject` (preserves attributed findings per task)
  - No REJECT & any NEEDS_HUMAN -> `needs_human` (merges structured multi-question options per task)
- Out-of-scope findings are surfaced as structured proposals; the reviewer CLI itself stays strictly read-only
  while server-side verdict settlement may auto-enqueue P0/P1 defects.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import math
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from ..core.review_policy import candidate_reviewer_config, review_post_land_cfg, review_pre_land_cfg
from ..core.errors import ValidationError
from ..core.schema import check_git_sha, sha256_json
from ..core.tasks.fsm import completion_review_scope
from ..core.tasks import acceptance_contract_sha256, find_paths_outside_owned
from ..harnesses.registry import HarnessRegistry as ReviewerHarnessRegistry, get_reviewer_harness_registry
from ..harnesses.headless import (
    extract_structured_json_for_schema,
    run_readonly_harness_json,
)

from ..core.reviewer_defaults import COMPLEMENTARY_FAMILIES, DEFAULT_BATCH_REVIEWERS, DEFAULT_REVIEWER_PROFILES
from .review_delta import _delta_baseline_issue
from .review_scope import finding_scope, review_file_scope
from .rework_diagnosis import DIAGNOSIS_SCHEMA, with_diagnostic_role
from .review_plan import DeadlineCancelEvent, FirstPassPlan, attempt_profile, merge_first_pass_findings
from .reviewer_profiles import (
    ReviewerProfile, canonical_family, infer_task_author_family, infer_task_author_model, normalize_model_family,
    resolve_author_model_review_prompt, resolve_reviewer_profiles, select_fixed_post_land_reviewers,
    select_reviewers_for_author_family,
)

# Project-level `review.post_land.author_model_review_prompts` remains configurable per project;
# keep core defaults empty rather than hardcoding model-specific prompt crutches.
DEFAULT_AUTHOR_MODEL_REVIEW_PROMPTS: dict[str, str] = {}

_QUOTA_RESET_DURATION_RE = re.compile(
    r"(?:resets?\s+in|try\s+again\s+in|retry\s+(?:after|in)|available\s+in)\s*"
    r"(?:(?P<days>\d+)\s*d(?:ays?)?\s*)?"
    r"(?:(?P<hours>\d+)\s*h(?:ours?|rs?)?\s*)?"
    r"(?:(?P<mins>\d+)\s*m(?:in(?:ute)?s?)?\s*)?"
    r"(?:(?P<secs>\d+)\s*s(?:ec(?:ond)?s?)?)?",
    re.IGNORECASE,
)

_QUOTA_PATTERNS: tuple[str, ...] = (
    "resource_exhausted",
    "individual quota reached",
    "third-party quota",
    "quota reached",
    "quota exceeded",
    "quota exhausted",
    "quota limit",
    "daily quota",
    "weekly quota",
    "monthly quota",
    "exceeded your current quota",
    "insufficient_quota",
    "insufficient quota",
    "usage limit",
    "usage cap",
    "spending limit",
    "plan limit",
    "limit reached",
    "hit your limit",
    "credit balance",
    "exhausted your capacity",
    "capacity exhausted",
    "model_capacity_exhausted",
    "model capacity",
    "upgrade your subscription",
    "out of quota",
    "quota_exhausted",
)

_RATE_LIMIT_PATTERNS: tuple[str, ...] = (
    "code 429",
    "status 429",
    "http 429",
    "429 too many requests",
    "too many requests",
    "rate limit",
    "rate_limit",
    "rate_limit_exceeded",
    "ratelimit",
    "rate_limited",
    "throttl",
    "overloaded_error",
    "overloaded",
    "high demand",
)

_SESSION_START_PATTERNS: tuple[str, ...] = (
    "failed to start conversation",
    "empty conversation id",
    "conversation id is empty",
    "missing conversation id",
    "unable to start session",
    "failed to create session",
    "session start failed",
    "session_start_failed",
    "empty_session",
    "empty session",
)

_TIMEOUT_PATTERNS: tuple[str, ...] = (
    "timed out",
    "timeout",
    "deadline exceeded",
    "context deadline exceeded",
    "print-timeout",
)

_RETRYABLE_CLI_PATTERNS: tuple[str, ...] = (
    "service unavailable",
    "http 500",
    "http 502",
    "http 503",
    "http 504",
    "status 500",
    "status 502",
    "status 503",
    "status 504",
    "code 500",
    "internal server error",
    "bad gateway",
    "gateway timeout",
    "connection refused",
    "connection reset",
    "econnreset",
    "etimedout",
    "econnrefused",
    "socket hang up",
    "fetch failed",
    "temporarily unavailable",
)

_CLI_UNAVAILABLE_PATTERNS: tuple[str, ...] = (
    "cli_unavailable",
    "cli unavailable",
    "cli launch failed",
    "filenotfounderror",
    "command not found",
    "no such file or directory",
    "model not found",
    "model_not_found",
    "unknown model",
    "unsupported model",
    "model unavailable",
    "not logged in",
    "login required",
    "authentication failed",
    "unauthenticated",
    "unauthorized",
    "invalid api key",
    "token expired",
    "http 401",
    "status 401",
    "code 401",
    "http 403",
    "status 403",
    "code 403",
    "permission denied",
)

_INFRA_FAILOVER_CATEGORIES: frozenset[str] = frozenset(
    {
        "quota_exhausted",
        "rate_limited",
        "session_start_failed",
        "timeout",
        "cli_unavailable",
    }
)

_LINE_SUFFIX_RE = re.compile(r":\d+(?::\d+)?(?:-\d+)?$")
_SAFE_SLUG_RE = re.compile(r"[^a-z0-9]+")
_SEVERITY_RANK: dict[str, int] = {"blocker": 0, "major": 1, "minor": 2}
_VALID_FINDING_SCOPES: tuple[str, ...] = ("core_ac", "previous_finding", "direct_regression", "edge_case", "data_integrity")
_LOCKED_RULE = "a reproducible frozen finding with its exact finding_id"
_DELTA_ANCHOR_RE = re.compile(r"[^\s:`]+:[1-9]\d*\b")
_REGRESSION_RULE = ("a direct_regression (P0/P1) introduced or made newly reachable by the delta. "
                    "In regression_cause identify the changed line as path:line (old:path:line for a deletion). Quote the exact failing line in evidence_quote at location. Explain which hunk "
                    "caused the failure or made it newly reachable")
_BLOCKER_RULE = "a blocker with a quoted location and detail demonstrating failure of an original core_ac or a data_integrity violation"
_CHECK_STATUSES = ("closed", "insufficient_evidence", "reproducible")
DEFAULT_INFRA_BACKOFF_SCHEDULE_SEC: tuple[int, ...] = (300, 900, 1800, 3600)
DEFAULT_INHERIT_LABEL_PREFIXES: tuple[str, ...] = ("domain:",)
_DEFAULT_SINGLE_REVIEWER_LABELS = ("review:followup", "review:out-of-scope")
_METADATA_LABEL_PREFIXES: tuple[str, ...] = (
    "env:",
    "priority:",
    "scope:",
    "review:",
    "track:",
    "status:",
    "acceptance:",
)


def _normalize_label_prefixes(raw: Any) -> tuple[str, ...]:
    """Normalize a sequence of label prefixes into deduplicated lowercase strings."""
    if not isinstance(raw, (list, tuple, set)):
        return ()
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        val = item.strip().lower()
        if val and val not in out:
            out.append(val)
    return tuple(out)


def compute_infra_retry_backoff_seconds(
    retry_count: int,
    *,
    schedule_sec: tuple[int, ...] | list[int] = DEFAULT_INFRA_BACKOFF_SCHEDULE_SEC,
    max_seconds: int = 3600,
) -> int:
    """Compute bounded exponential backoff (5m -> 15m -> 30m -> capped at 60m) for retryable infra failures."""
    n = max(1, int(retry_count))
    seq = [max(1, int(s)) for s in schedule_sec if int(s) > 0] or list(DEFAULT_INFRA_BACKOFF_SCHEDULE_SEC)
    idx = min(n - 1, len(seq) - 1)
    return min(max(1, int(max_seconds)), seq[idx])


def parse_quota_reset_seconds(
    error_text: str,
    *,
    default_ttl_sec: float = 1800.0,
    max_ttl_sec: float = 43200.0,
) -> float:
    """Parse provider reset countdown (e.g. `Resets in 57h12m15s`) into a bounded cooldown TTL."""
    base = max(0.0, float(default_ttl_sec))
    cap = max(base, float(max_ttl_sec))
    text = str(error_text or "")
    for match in _QUOTA_RESET_DURATION_RE.finditer(text):
        days = float(match.group("days") or 0)
        hours = float(match.group("hours") or 0)
        mins = float(match.group("mins") or 0)
        secs = float(match.group("secs") or 0)
        total = days * 86400 + hours * 3600 + mins * 60 + secs
        if total > 0:
            return min(cap, max(base, total))
    return base


def classify_reviewer_error(error_text: str) -> dict[str, Any]:
    """Classify reviewer CLI/infrastructure errors into clean, retryable Chinese summaries.

    Categories: `quota_exhausted` | `rate_limited` | `session_start_failed` | `timeout` | `cli_error`.
    Never echoes raw JSON stacks, stderr dumps, or cross-task error payloads in `summary_zh`.
    """
    low = str(error_text or "").strip().lower()
    if any(pat in low for pat in _QUOTA_PATTERNS):
        return {
            "category": "quota_exhausted",
            "retryable": True,
            "summary_zh": "裁判模型配额已耗尽，可切换备用裁判或等待额度恢复后重试",
        }
    if any(pat in low for pat in _RATE_LIMIT_PATTERNS) or re.search(r"\b429\b", low):
        return {
            "category": "rate_limited",
            "retryable": True,
            "summary_zh": "裁判接口触发限流（429），可稍后或切换备用裁判重试",
        }
    if any(pat in low for pat in _SESSION_START_PATTERNS):
        return {
            "category": "session_start_failed",
            "retryable": True,
            "summary_zh": "裁判 CLI 会话启动失败（空会话 ID），属于临时基础设施故障，可重试",
        }
    if any(pat in low for pat in _TIMEOUT_PATTERNS):
        return {
            "category": "timeout",
            "retryable": True,
            "summary_zh": "裁判执行超时，可重试或缩小单任务审查范围",
        }
    if any(pat in low for pat in _RETRYABLE_CLI_PATTERNS):
        return {
            "category": "cli_error",
            "retryable": True,
            "summary_zh": "裁判服务临时不可用（网络/网关异常），属于基础设施故障，可重试",
        }
    if any(pat in low for pat in _CLI_UNAVAILABLE_PATTERNS):
        return {
            "category": "cli_unavailable",
            "retryable": False,
            "summary_zh": "裁判 CLI 不可用或启动失败（非代码缺陷），可切换备用裁判或检查运行环境",
        }
    return {
        "category": "cli_error",
        "retryable": False,
        "summary_zh": "裁判 CLI 执行异常（非代码缺陷），请检查裁判运行环境后重试",
    }


def _extract_run_error_info(run: dict[str, Any]) -> dict[str, Any]:
    raw_err = str(run.get("error") or "").strip()
    existing = run.get("error_info")
    if isinstance(existing, dict) and "category" in existing and "summary_zh" in existing:
        return {
            "category": str(existing.get("category") or "cli_error"),
            "retryable": bool(existing.get("retryable", False)),
            "summary_zh": str(existing.get("summary_zh") or "裁判 CLI 执行异常（非代码缺陷）"),
        }
    return classify_reviewer_error(raw_err or "reviewer failed")


def is_reviewer_infra_error(run: dict[str, Any]) -> bool:
    """Return True iff a failed reviewer run hit a pure infrastructure error eligible for in-batch failover."""
    if run.get("ok") and isinstance(run.get("payload"), dict):
        return False
    info = _extract_run_error_info(run)
    cat = str(info.get("category") or "cli_error").strip().lower()
    return bool(info.get("retryable", False)) or cat in _INFRA_FAILOVER_CATEGORIES


def _normalize_rel_path(raw: str) -> str:
    """Normalize a repo-relative file path or finding location (stripping line numbers & wrappers)."""
    text = str(raw or "").strip().strip("`'\"").replace("\\", "/")
    if not text:
        return ""
    # Strip trailing `:line` / `:line:col` / `:start-end` suffixes from finding locations
    text = _LINE_SUFFIX_RE.sub("", text).strip()
    # Drop optional line ranges written like `path (L10-L20)`
    if " (" in text and text.endswith(")"):
        text = text.split(" (", 1)[0].strip()
    while text.startswith("./"):
        text = text[2:]
    text = text.lstrip("/").rstrip("/")
    return text


def _top_domain_for_path(norm_path: str) -> str:
    parts = [p for p in norm_path.split("/") if p]
    if not parts:
        return "general"
    if len(parts) == 1:
        return "root"
    return parts[0]


def _rework_group_for_path(norm_path: str) -> str:
    parts = [p for p in norm_path.split("/") if p]
    if not parts:
        return "general"
    if len(parts) == 1:
        return "root"
    if len(parts) >= 3:
        return f"{parts[0]}/{parts[1]}"
    return parts[0]


def check_task_granularity(
    task: dict[str, Any],
    *,
    max_paths: int = 15,
    max_top_domains: int = 3,
) -> dict[str, Any] | None:
    """Detect oversized tasks (`owned_paths > max_paths` or spanning `> max_top_domains`) and emit split advice."""
    raw_paths = task.get("owned_paths") or []
    seen: set[str] = set()
    unique_paths: list[str] = []
    for p in raw_paths:
        np = _normalize_rel_path(str(p))
        if np and np not in seen:
            seen.add(np)
            unique_paths.append(np)

    paths_by_domain: dict[str, list[str]] = {}
    for np in unique_paths:
        dom = _top_domain_for_path(np)
        paths_by_domain.setdefault(dom, []).append(np)

    sorted_domains = sorted(paths_by_domain.keys())
    reasons: list[str] = []
    if len(unique_paths) > max_paths:
        reasons.append("owned_paths_exceeded")
    if len(sorted_domains) > max_top_domains:
        reasons.append("top_domains_exceeded")
    if not reasons:
        return None

    tid = str(task.get("task_id") or "").strip()
    parts_zh: list[str] = []
    if "owned_paths_exceeded" in reasons:
        parts_zh.append(f"涉及 {len(unique_paths)} 个 owned_paths（建议 <= {max_paths}）")
    if "top_domains_exceeded" in reasons:
        parts_zh.append(f"横跨 {len(sorted_domains)} 个顶层域（{', '.join(sorted_domains)}，建议 <= {max_top_domains}）")

    suggested_splits = [
        {
            "domain": dom,
            "path_count": len(paths_by_domain[dom]),
            "owned_paths": list(paths_by_domain[dom]),
        }
        for dom in sorted_domains
    ]
    return {
        "oversized": True,
        "task_id": tid,
        "path_count": len(unique_paths),
        "max_paths": max_paths,
        "top_domains": sorted_domains,
        "domain_count": len(sorted_domains),
        "max_top_domains": max_top_domains,
        "reasons": reasons,
        "paths_by_domain": {dom: list(paths_by_domain[dom]) for dom in sorted_domains},
        "suggested_splits": suggested_splits,
        "warning_zh": (
            f"任务 {tid or '当前任务'} 粒度过大（{'且'.join(parts_zh)}），"
            f"易引发多轮循环返工与长耗时重跑，建议按顶层域拆分为独立小任务分别验证合入。"
        ),
    }


def plan_rework_subtasks_from_feedback(
    task: dict[str, Any],
    review_feedback: dict[str, Any],
) -> list[dict[str, Any]]:
    """Group review findings by directory/file domain into disjoint, focused rework subtasks."""
    raw_findings = review_feedback.get("findings") if isinstance(review_feedback, dict) else None
    if not isinstance(raw_findings, list) or not raw_findings:
        return []

    parent_id = str(task.get("task_id") or "task").strip() or "task"
    parent_title = str(task.get("title") or parent_id).strip() or parent_id

    groups: dict[str, dict[str, Any]] = {}
    for item in raw_findings:
        if not isinstance(item, dict):
            continue
        detail = str(item.get("detail") or "").strip()
        if not detail:
            continue
        raw_loc = str(item.get("location") or "").strip()
        norm_path = _normalize_rel_path(raw_loc)
        group_key = _rework_group_for_path(norm_path)
        sev = str(item.get("severity") or "major").strip().lower()
        if sev not in _SEVERITY_RANK:
            sev = "major"
        norm_finding = {
            "finding_id": item.get("finding_id") or finding_fingerprint(item),
            "severity": sev,
            "confidence": item.get("confidence"),
            "location": raw_loc or norm_path,
            "path": norm_path,
            "evidence_quote": str(item.get("evidence_quote") or "").strip()[:300],
            "detail": detail,
            "source": str(item.get("source") or "").strip(),
        }
        grp = groups.setdefault(group_key, {"paths": set(), "findings": []})
        if norm_path:
            grp["paths"].add(norm_path)
        grp["findings"].append(norm_finding)

    if not groups:
        return []

    def _group_sort_key(item: tuple[str, dict[str, Any]]) -> tuple[int, int, str]:
        gkey, gval = item
        best_rank = min(_SEVERITY_RANK.get(f["severity"], 1) for f in gval["findings"])
        return (best_rank, -len(gval["findings"]), gkey)

    ordered_groups = sorted(groups.items(), key=_group_sort_key)
    subtasks: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for idx, (group_key, gval) in enumerate(ordered_groups, 1):
        g_findings = sorted(
            gval["findings"],
            key=lambda f: (_SEVERITY_RANK.get(f["severity"], 1), f["path"], f["location"], f["detail"]),
        )
        slug = _SAFE_SLUG_RE.sub("-", group_key.lower()).strip("-")[:24] or f"part{idx}"
        cand_id = f"{parent_id}-rework-{idx}-{slug}"
        while cand_id in used_ids:
            cand_id = f"{cand_id}-{idx}"
        used_ids.add(cand_id)

        owned_paths = sorted(gval["paths"])
        acceptance: list[str] = []
        seen_ac: set[str] = set()
        for f in g_findings:
            loc_prefix = f"[{f['location']}] " if f["location"] else ""
            ac_line = f"修复（{f['severity']}）{loc_prefix}{f['detail']}"
            if ac_line not in seen_ac:
                seen_ac.add(ac_line)
                acceptance.append(ac_line)
        acceptance.append(f"针对域 `{group_key}` 补充或更新回归测试并通过定向验证")

        subtasks.append(
            {
                "suggested_id": cand_id,
                "parent_task_id": parent_id,
                "domain": group_key,
                "title": f"[返工/{group_key}] {parent_title}（{len(g_findings)} 项缺陷）",
                "owned_paths": owned_paths,
                "acceptance": acceptance,
                "findings": g_findings,
            }
        )
    return subtasks


BATCH_VERDICT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["results", "out_of_scope_proposals"],
    "additionalProperties": False,
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["task_id", "verdict", "summary", "findings", "questions", "locked_finding_statuses"],
                "additionalProperties": False,
                "properties": {
                    "task_id": {"type": "string"},
                    "verdict": {"type": "string", "enum": ["pass", "reject", "needs_human"]},
                    "summary": {"type": "string"},
                    "locked_finding_statuses": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["finding_id", "status", "evidence"],
                            "properties": {
                                "finding_id": {"type": "string"},
                                "status": {"type": "string", "enum": list(_CHECK_STATUSES)},
                                "evidence": {"type": "string"},
                            },
                        },
                    },
                    "findings": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["severity", "confidence", "location", "evidence_quote", "detail", "scope", "finding_id", "regression_cause", "diagnosis"],
                            "additionalProperties": False,
                            "properties": {
                                "diagnosis": DIAGNOSIS_SCHEMA,
                                "finding_id": {"type": "string", "description": "Copy the frozen ID for the same defect. Use an empty string for a new finding."},
                                "regression_cause": {"type": "string", "description": "For direct_regression name the delta path:line and explain the introduced or newly reachable failure, otherwise empty."},
                                "severity": {"type": "string", "enum": ["blocker", "major", "minor"]},
                                "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                                "location": {"type": "string"},
                                "evidence_quote": {"type": "string"},
                                "detail": {"type": "string"},
                                "scope": {
                                    "type": "string",
                                    "enum": list(_VALID_FINDING_SCOPES),
                                },
                            },
                        },
                    },
                    "questions": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["id", "question", "multi_select", "options"],
                            "additionalProperties": False,
                            "properties": {
                                "id": {"type": "string"},
                                "question": {"type": "string"},
                                "multi_select": {"type": "boolean"},
                                "options": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "required": ["label", "detail", "recommended"],
                                        "additionalProperties": False,
                                        "properties": {
                                            "label": {"type": "string"},
                                            "detail": {"type": "string"},
                                            "recommended": {"type": "boolean"},
                                        },
                                    },
                                },
                            },
                        },
                    },
                },
            },
        },
        "out_of_scope_proposals": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["severity", "title", "detail", "source_task_id", "files"],
                "additionalProperties": False,
                "properties": {
                    "severity": {"type": "string", "enum": ["P0", "P1", "P2"]},
                    "source_task_id": {"type": ["string", "null"]},
                    "files": {"type": "array", "items": {"type": "string"}},
                    "title": {"type": "string"},
                    "detail": {"type": "string"},
                },
            },
        },
    },
}


def select_reviewers_for_task(
    task_packet: dict[str, Any],
    author_family: str,
    profiles: dict[str, ReviewerProfile],
    *,
    policy: dict[str, Any] | None = None,
    disabled_profiles: Sequence[str] | set[str] = (),
    cooldown_profiles: Sequence[str] | set[str] = (),
    strict_cooldown_skip: bool = False,
    workdir: Path | None = None,
) -> list[ReviewerProfile]:
    """Route by model family and availability, falling back to same-family models when heterogeneous reviewers are unavailable."""
    disabled_set = {str(x).strip() for x in disabled_profiles if str(x).strip()}
    cooldown_set = {str(x).strip() for x in cooldown_profiles if str(x).strip()}
    # Core supplies the same exclusions to standby routing via disabled_reviewers.
    # Keep the original slot count when replacing those temporarily unavailable primaries.
    shared_cooldowns = set((policy or {}).get("cooldown_profiles") or ())
    cooldown_set.update(shared_cooldowns)
    hard_cooldowns = shared_cooldowns if strict_cooldown_skip else set()
    allow_same_family = bool((policy or {}).get("allow_same_family_failover", True))
    base_chosen = select_reviewers_for_author_family(
        author_family, profiles, disabled_profiles=disabled_set - shared_cooldowns,
    )
    chosen = select_reviewers_for_author_family(
        author_family, profiles, disabled_profiles=disabled_set | cooldown_set,
    )
    chosen_ids = {p.profile_id for p in chosen}
    if cooldown_set and len(chosen) < len(base_chosen):
        standby = select_failover_candidates(
            [],
            chosen_ids,
            available_profiles=profiles,
            disabled_profiles=disabled_set | cooldown_set,
            author_families=(author_family,),
            allow_same_family_failover=False,
            max_candidates=len(base_chosen) - len(chosen),
        )
        for cand in standby:
            chosen.append(cand["profile"])
            chosen_ids.add(cand["profile_id"])

    strict_min = max(1, int((policy or {}).get("min_valid_reviewers", 1)))
    if policy and not bool(policy.get("allow_partial_pass", True)):
        strict_min = max(strict_min, len(base_chosen) or 1)
    target_min = max(1, min(len(base_chosen), strict_min) if base_chosen else strict_min)

    if allow_same_family and (not chosen or len(chosen) < target_min):
        same_fam_standby = select_failover_candidates(
            [],
            chosen_ids,
            available_profiles=profiles,
            disabled_profiles=disabled_set | cooldown_set,
            author_families=(author_family,),
            allow_same_family_failover=True,
            max_candidates=target_min - len(chosen),
        )
        for cand in same_fam_standby:
            chosen.append(cand["profile"])
            chosen_ids.add(cand["profile_id"])

    if not chosen or (base_chosen and len(chosen) < min(len(base_chosen), strict_min)):
        for prof in base_chosen:
            if prof.profile_id not in chosen_ids and prof.profile_id not in hard_cooldowns:
                chosen.append(prof)
                chosen_ids.add(prof.profile_id)
            if len(chosen) >= min(len(base_chosen), strict_min):
                break
    if not chosen and allow_same_family:
        cooling_same = select_failover_candidates(
            [],
            chosen_ids,
            available_profiles=profiles,
            disabled_profiles=disabled_set | hard_cooldowns,
            author_families=(author_family,),
            allow_same_family_failover=True,
            max_candidates=target_min,
        )
        for cand in cooling_same:
            chosen.append(cand["profile"])
            chosen_ids.add(cand["profile_id"])
    if hard_cooldowns and len(chosen) < target_min:
        return []
    if not policy or not policy.get("lightweight_single_reviewer") or len(chosen) <= 1:
        return chosen

    ctx = task_packet.get("context") or {}
    if (
        any((p.get("goal_alignment") or {}).get("unaccepted_items") for p in (task_packet, ctx))
        or task_packet.get("changed_files_verified") is False
        or extract_task_rereview_meta(task_packet)["review_reject_count"]
        or int(task_packet.get("priority", 100)) < int(policy.get("single_reviewer_min_priority", 25))
    ):
        return chosen
    labels = {str(label).strip().lower() for p in (task_packet, ctx) for label in p.get("labels") or []}
    if (
        labels.intersection(policy.get("single_reviewer_labels", _DEFAULT_SINGLE_REVIEWER_LABELS))
        or ctx.get("source") == "acceptance_proposal"
        or 0 < len(resolve_effective_task_paths(task_packet, workdir=workdir)) <= int(policy.get("single_reviewer_max_paths", 4))
    ):
        return chosen[:1]
    return chosen


def _normalize_profile_map(
    available_profiles: dict[str, ReviewerProfile] | dict[str, dict[str, Any]] | Sequence[ReviewerProfile] | Sequence[str] | None,
    *,
    fallback_catalog: dict[str, ReviewerProfile] | None = None,
    registry: ReviewerHarnessRegistry | None = None,
) -> dict[str, ReviewerProfile]:
    """Normalize profile specs (mapping, ReviewerProfile list, or profile ID list) into an ordered map."""
    if available_profiles is None:
        return {}
    reg = registry if registry is not None else get_reviewer_harness_registry()
    catalog = fallback_catalog if fallback_catalog is not None else resolve_reviewer_profiles(None, registry=reg)
    out: dict[str, ReviewerProfile] = {}
    if isinstance(available_profiles, dict):
        for pid, val in available_profiles.items():
            if isinstance(val, ReviewerProfile):
                out[val.profile_id] = val
            elif isinstance(val, dict):
                prof = ReviewerProfile.from_dict(str(pid), val, registry=reg)
                if prof is not None:
                    out[prof.profile_id] = prof
        return out
    for item in available_profiles:
        if isinstance(item, ReviewerProfile):
            out[item.profile_id] = item
        elif isinstance(item, str):
            pid = item.strip()
            if pid and pid in catalog:
                out[pid] = catalog[pid]
    return out


def select_failover_candidates(
    failed_profiles: Sequence[str],
    already_tried: Sequence[str] | set[str],
    *,
    available_profiles: dict[str, ReviewerProfile] | dict[str, dict[str, Any]] | Sequence[ReviewerProfile] | Sequence[str],
    disabled_profiles: Sequence[str] | set[str] = (),
    author_families: Sequence[str] | set[str] = (),
    allow_same_family_failover: bool = True,
    max_candidates: int | None = None,
    registry: ReviewerHarnessRegistry | None = None,
) -> list[dict[str, Any]]:
    """Select ordered standby reviewer profiles to replace infra-failed reviewers in-batch.

    Returns candidate dicts:
    `{"profile_id": str, "profile": ReviewerProfile, "family": str, "degraded_same_family": bool}`.

    Selection order:
    - Excludes every profile in `already_tried`, `failed_profiles`, and `disabled_profiles`.
    - Priority 1: Standby profiles whose model `family` is NOT in `author_families` (strict cross-family independence).
    - Priority 2 (only when `allow_same_family_failover=True`): Remaining unused enabled standby profiles whose
      model `family` IS in `author_families`, explicitly tagged with `"degraded_same_family": True`.
    """
    reg = registry if registry is not None else get_reviewer_harness_registry()
    prof_map = _normalize_profile_map(available_profiles, registry=reg)
    excluded = (
        {str(x).strip() for x in already_tried if str(x).strip()}
        | {str(x).strip() for x in failed_profiles if str(x).strip()}
        | {str(x).strip() for x in disabled_profiles if str(x).strip()}
    )
    author_fam_set: set[str] = set()
    for raw_fam in author_families:
        s = str(raw_fam or "").strip().lower()
        if not s:
            continue
        author_fam_set.add(canonical_family(s))

    cross_family: list[dict[str, Any]] = []
    same_family: list[dict[str, Any]] = []
    for pid, prof in prof_map.items():
        if pid in excluded:
            continue
        fam = prof.resolved_family()
        if fam in author_fam_set:
            if allow_same_family_failover:
                same_family.append(
                    {
                        "profile_id": pid,
                        "profile": prof,
                        "family": fam,
                        "degraded_same_family": True,
                    }
                )
        else:
            cross_family.append(
                {
                    "profile_id": pid,
                    "profile": prof,
                    "family": fam,
                    "degraded_same_family": False,
                }
            )
    ordered = cross_family + same_family
    if max_candidates is not None:
        return ordered[: max(0, int(max_candidates))]
    return ordered


def resolve_effective_expected_reviewers(
    expected_reviewers_by_task: dict[str, list[str]] | None,
    reviewer_runs: list[dict[str, Any]],
) -> dict[str, list[str]] | None:
    """Apply successful replacements and intentional short circuits to each task's quorum."""
    if expected_reviewers_by_task is None:
        return None
    effective: dict[str, list[str]] = {
        str(tid): [str(rid) for rid in rids]
        for tid, rids in expected_reviewers_by_task.items()
    }
    for run in reviewer_runs:
        if not isinstance(run, dict):
            continue
        prof = run.get("profile") or {}
        rep_id = str(prof.get("id") or "").strip()
        skipped_by_task = run.get("short_circuited_profiles") or {}
        if isinstance(skipped_by_task, list):
            # Slot callbacks/checkpoints carry just one task's list; batch runs carry a map.
            results = (run.get("payload") or {}).get("results") or []
            skipped_by_task = {item.get("task_id"): skipped_by_task for item in results}
        for tid, skipped in skipped_by_task.items():
            if tid in effective:
                effective[tid] = [pid for pid in effective[tid] if pid not in skipped]
        task_fo_map = run.get("task_failover_map") if isinstance(run.get("task_failover_map"), dict) else None
        if task_fo_map is not None:
            for tid, ev in task_fo_map.items():
                if not isinstance(ev, dict) or not ev.get("succeeded"):
                    continue
                if tid not in effective:
                    continue
                replacement = str(ev.get("replacement_profile") or rep_id).strip()
                origin = str(ev.get("origin_profile") or ev.get("failed_profile") or "").strip()
                failed = str(ev.get("failed_profile") or "").strip()
                if not replacement or replacement in effective[tid]:
                    continue
                target = origin if origin in effective[tid] else (failed if failed in effective[tid] else "")
                if target:
                    idx = effective[tid].index(target)
                    effective[tid][idx] = replacement
        else:
            events = run.get("failover_events") if isinstance(run.get("failover_events"), list) else []
            if not events and run.get("failover_for") and run.get("ok") and isinstance(run.get("payload"), dict):
                events = [
                    {
                        "task_id": None,
                        "origin_profile": str(run["failover_for"]),
                        "failed_profile": str(run.get("failover_replaced") or run["failover_for"]),
                        "replacement_profile": rep_id,
                        "succeeded": True,
                    }
                ]
            for ev in events:
                if not isinstance(ev, dict) or not ev.get("succeeded"):
                    continue
                replacement = str(ev.get("replacement_profile") or rep_id).strip()
                origin = str(ev.get("origin_profile") or ev.get("failed_profile") or "").strip()
                failed = str(ev.get("failed_profile") or "").strip()
                if not replacement:
                    continue
                ev_tid = ev.get("task_id")
                tids = [str(ev_tid)] if ev_tid else list(effective.keys())
                for tid in tids:
                    if tid not in effective or replacement in effective[tid]:
                        continue
                    target = origin if origin in effective[tid] else (failed if failed in effective[tid] else "")
                    if target:
                        idx = effective[tid].index(target)
                        effective[tid][idx] = replacement
    return effective


def acceptance_batch_policy(project_config: dict[str, Any] | None, *,
                            registry: ReviewerHarnessRegistry | None = None) -> dict[str, Any]:
    """Return normalized batch-review policy (`batch_size=4`, `max_wait_hours=6.0`, etc.)."""
    acc_cfg = review_post_land_cfg(project_config)
    registry = registry or get_reviewer_harness_registry(project_config)
    profiles = resolve_reviewer_profiles(project_config, registry=registry)
    default_pair = acc_cfg.get("default_reviewers")
    if isinstance(default_pair, list) and default_pair:
        default_reviewers = [str(x) for x in default_pair if str(x) in profiles]
    else:
        default_reviewers = [r for r in DEFAULT_BATCH_REVIEWERS if r in profiles]
    signoff_items = [str(x).strip() for x in (acc_cfg.get("human_signoff_items") or []) if str(x).strip()]
    manual_tasks = [str(x).strip() for x in (acc_cfg.get("manual_acceptance_tasks") or []) if str(x).strip()]
    disabled_revs = [str(x).strip() for x in (acc_cfg.get("disabled_reviewers") or []) if str(x).strip()]
    fallback_revs = [str(x).strip() for x in (acc_cfg.get("fallback_reviewers") or []) if str(x).strip() in profiles]
    rubric_notes = [str(x).strip() for x in (acc_cfg.get("rubric_notes") or []) if str(x).strip()]
    rubric_file = str(acc_cfg.get("rubric_file") or "").strip() or None
    if "inherit_label_prefixes" in acc_cfg and acc_cfg.get("inherit_label_prefixes") is not None:
        inherit_label_prefixes = list(_normalize_label_prefixes(acc_cfg.get("inherit_label_prefixes")))
    else:
        inherit_label_prefixes = list(DEFAULT_INHERIT_LABEL_PREFIXES)
    semantic_bucket_prefixes = list(_normalize_label_prefixes(acc_cfg.get("semantic_bucket_prefixes")))
    default_author_fam = canonical_family(acc_cfg.get("default_author_family")) or "gpt"
    raw_max_failover = acc_cfg.get("max_failover_attempts")
    max_failover_attempts = max(0, int(raw_max_failover)) if raw_max_failover is not None else None
    raw_author_prompts = acc_cfg.get("author_model_review_prompts")
    author_model_review_prompts = dict(DEFAULT_AUTHOR_MODEL_REVIEW_PROMPTS)
    if isinstance(raw_author_prompts, dict):
        for k, v in raw_author_prompts.items():
            key = str(k or "").strip().lower()
            if not key:
                continue
            if v is None or not str(v).strip():
                author_model_review_prompts.pop(key, None)
            else:
                author_model_review_prompts[key] = str(v).strip()
    escalating_order = [
        str(x).strip()
        for x in (acc_cfg.get("escalating_preferred_order") or [])
        if str(x).strip() in profiles
    ]
    raw_rework_wait = acc_cfg.get("rework_max_wait_hours")
    rework_max_wait_hours = max(0.05, float(raw_rework_wait)) if raw_rework_wait is not None else None
    quota_cooldown_sec = max(0, int(acc_cfg.get("quota_cooldown_sec", 1800)))
    quota_cooldown_max_sec = max(quota_cooldown_sec, int(acc_cfg.get("quota_cooldown_max_sec", 43200)))
    return {
        "enabled": acc_cfg.get("enabled", True),
        "review_scope": completion_review_scope(project_config or {}),
        "batch_size": max(1, int(acc_cfg.get("batch_size", 4))),
        "max_workers": max(1, min(16, int(acc_cfg.get("max_workers", 6)))),
        "max_wait_hours": max(0.05, float(acc_cfg.get("max_wait_hours", 6.0))),
        "rework_max_wait_hours": rework_max_wait_hours,
        "max_auto_rejects": max(1, int(acc_cfg.get("max_auto_rejects", 2))),
        "bounded_repair": acc_cfg.get("bounded_repair", "off"),
        "auto_lock_on_first_reject": bool(acc_cfg.get("auto_lock_on_first_reject", False)),
        "scope_lock_single_reviewer_downgrade": bool(acc_cfg.get("scope_lock_single_reviewer_downgrade", False)),
        "auto_split_on_non_blocking_max_rejects": bool(acc_cfg.get("auto_split_on_non_blocking_max_rejects", False)),
        "auto_converge_extra_rounds": max(0, min(2, int(acc_cfg.get("auto_converge_extra_rounds", 0)))),
        "min_reject_confidence": max(0.0, min(1.0, float(acc_cfg.get("min_reject_confidence", 0.75)))),
        "allow_partial_pass": bool(acc_cfg.get("allow_partial_pass", True)),
        "min_valid_reviewers": max(1, int(acc_cfg.get("min_valid_reviewers", 1))),
        "infra_backoff_max_sec": max(60, int(acc_cfg.get("infra_backoff_max_sec", 3600))),
        "coalesce_enabled": bool(acc_cfg.get("coalesce_enabled", True)),
        "execution_mode": "escalating" if str(acc_cfg.get("execution_mode") or "parallel").strip().lower() == "escalating" else "parallel",
        "escalating_preferred_order": escalating_order,
        "coalesce_fallback_pack": bool(acc_cfg.get("coalesce_fallback_pack", False)),
        "coalesce_fallback_max_paths": max(1, int(acc_cfg.get("coalesce_fallback_max_paths", 5))),
        "lightweight_single_reviewer": bool(acc_cfg.get("lightweight_single_reviewer", False)),
        "single_reviewer_min_priority": int(acc_cfg.get("single_reviewer_min_priority", 25)),
        "single_reviewer_max_paths": max(1, int(acc_cfg.get("single_reviewer_max_paths", 4))),
        "single_reviewer_labels": [
            str(x).strip().lower() for x in (acc_cfg.get("single_reviewer_labels") or _DEFAULT_SINGLE_REVIEWER_LABELS)
            if str(x).strip()
        ],
        "precompute_diff_max_chars": max(0, int(acc_cfg.get("precompute_diff_max_chars", 0))),
        "quota_cooldown_sec": quota_cooldown_sec,
        "quota_cooldown_max_sec": quota_cooldown_max_sec,
        "author_model_review_prompts": author_model_review_prompts,
        "coalesce_max_tasks": max(1, min(6, int(acc_cfg.get("coalesce_max_tasks", 3)))),
        "coalesce_max_paths": max(1, int(acc_cfg.get("coalesce_max_paths", 16))),
        "coalesce_max_prompt_chars": max(2000, int(acc_cfg.get("coalesce_max_prompt_chars", 18000))),
        "max_transient_retries": max(0, min(3, int(acc_cfg.get("max_transient_retries", 0)))),
        "transient_retry_delay_sec": max(0.0, min(60.0, float(acc_cfg.get("transient_retry_delay_sec", 3.0)))),
        "checkpoint_ttl_hours": max(0.5, float(acc_cfg.get("checkpoint_ttl_hours", 24.0))),
        "heartbeat_interval_sec": max(1, min(300, int(acc_cfg.get("heartbeat_interval_sec", 45)))),
        "run_lease_ttl_sec": max(1, min(3600, int(acc_cfg.get("run_lease_ttl_sec", 180)))),
        "auto_route_by_author": bool(acc_cfg.get("auto_route_by_author", True)),
        "default_author_family": default_author_fam,
        "disabled_reviewers": disabled_revs,
        "fallback_reviewers": fallback_revs,
        "enable_failover": bool(acc_cfg.get("enable_failover", True)),
        "allow_same_family_failover": bool(acc_cfg.get("allow_same_family_failover", True)),
        "max_failover_attempts": max_failover_attempts,
        "default_reviewers": default_reviewers,
        "human_signoff_items": signoff_items,
        "manual_acceptance_tasks": manual_tasks,
        "rubric_notes": rubric_notes,
        "rubric_file": rubric_file,
        "inherit_label_prefixes": inherit_label_prefixes,
        "semantic_bucket_prefixes": semantic_bucket_prefixes,
        "available_harnesses": registry.list_names(),
        "harnesses": (project_config or {}).get("harnesses", {}),
        "profiles": {pid: p.to_dict() for pid, p in profiles.items()},
    }


def is_manual_acceptance_task(
    task: dict[str, Any],
    manual_task_ids: set[str] | tuple[str, ...] | list[str] = (),
) -> bool:
    """Single shared predicate determining whether a task requires manual/field-run evidence."""
    tid = str(task.get("task_id") or "")
    manual_set = {str(x).strip() for x in manual_task_ids if str(x).strip()}
    if tid in manual_set:
        return True
    ctx = task.get("context") or {}
    labels_lower = {str(lbl).strip().lower() for lbl in (ctx.get("labels") or []) if isinstance(lbl, str)}
    return "acceptance:manual" in labels_lower


def evaluate_batch_trigger(
    awaiting_tasks: list[dict[str, Any]],
    *,
    batch_size: int = 4,
    max_wait_hours: float = 6.0,
    rework_max_wait_hours: float | None = None,
    manual_task_ids: set[str] | tuple[str, ...] | list[str] = (),
    in_progress_task_ids: set[str] | tuple[str, ...] | list[str] = (),
    now: float | None = None,
) -> dict[str, Any]:
    """Classify `awaiting_acceptance` tasks into 4 disjoint buckets and check batch trigger."""
    ts_now = time.time() if now is None else now
    manual_set = {str(x).strip() for x in manual_task_ids if str(x).strip()}
    in_progress_set = {str(x).strip() for x in in_progress_task_ids if str(x).strip()}
    eligible: list[tuple[float, dict[str, Any]]] = []
    active_in_progress: list[str] = []
    excluded_manual: list[str] = []
    excluded_exempt: list[str] = []
    backoff_tasks: list[str] = []
    backoff_details: dict[str, dict[str, Any]] = {}
    unclassified_tasks: list[str] = []
    oldest_age_sec = 0.0
    oldest_rework_age_sec = 0.0
    rework_eligible_count = 0
    for t in awaiting_tasks:
        tid = str(t.get("task_id") or "")
        if tid in in_progress_set:
            active_in_progress.append(tid)
            continue
        if is_manual_acceptance_task(t, manual_set):
            excluded_manual.append(tid)
            continue
        if t.get("review_profile") == "exempt":
            excluded_exempt.append(tid)
            continue
        ctx = t.get("context") or {}
        comp = ctx.get("completion_summary") or {}
        commits = [c for c in (ctx.get("recent_commits") or []) if isinstance(c, dict)]
        head_sha = str(comp.get("commit_sha") or (commits[0].get("commit_sha") if commits else "") or "")
        goal_al = ctx.get("goal_alignment") if isinstance(ctx.get("goal_alignment"), dict) else {}
        live_unacc_ids = sorted(
            str(it.get("id") or it.get("code"))
            for it in (goal_al.get("unaccepted_items") or [])
            if isinstance(it, dict) and (it.get("id") or it.get("code"))
        )
        live_fp = sha256_json(
            {
                "commit_sha": head_sha,
                "description_cas_sha256": ctx.get("description_cas_sha256") or None,
                "issue_body_cas_sha256": ctx.get("issue_body_cas_sha256") or None,
                "acceptance_sha256": acceptance_contract_sha256(
                    t.get("acceptance") or [],
                    t.get("exploratory_acceptance") or ctx.get("exploratory_acceptance") or (),
                ),
                "node_ids": live_unacc_ids,
            }
        )
        backoff = (
            ctx.get("acceptance_infra_backoff")
            if isinstance(ctx.get("acceptance_infra_backoff"), dict)
            else None
        )
        if backoff is not None:
            next_after = float(backoff.get("next_review_after") or 0.0)
            backoff_fp = backoff.get("review_fingerprint")
            fp_matches = (not isinstance(backoff_fp, str) or not backoff_fp) or (backoff_fp == live_fp)
            if fp_matches and next_after > ts_now:
                backoff_tasks.append(tid)
                backoff_details[tid] = {
                    "retry_count": int(backoff.get("retry_count") or 1),
                    "backoff_sec": int(backoff.get("backoff_sec") or 0),
                    "next_review_after": next_after,
                    "remaining_sec": round(max(0.0, next_after - ts_now), 1),
                }
                continue
        last_rev = ctx.get("last_acceptance_review") if isinstance(ctx.get("last_acceptance_review"), dict) else {}
        if last_rev.get("verdict") in ("pass", "reject", "needs_human") and not bool(last_rev.get("infra_retryable")):
            prev_fp = last_rev.get("review_fingerprint")
            if isinstance(prev_fp, str) and prev_fp:
                if prev_fp == live_fp:
                    unclassified_tasks.append(tid)
                    continue
            elif head_sha and last_rev.get("commit_sha") == head_sha:
                # Legacy review record without fingerprint: only suppress if no unaccepted goal items remain for a PASS.
                if not (last_rev.get("verdict") == "pass" and live_unacc_ids):
                    unclassified_tasks.append(tid)
                    continue
        raw_landed_ts = comp.get("landed_at") or (commits[0].get("landed_at") if commits else None)
        awaiting_since = ctx.get("awaiting_acceptance_since")
        ref_ts = float(awaiting_since or raw_landed_ts or t.get("updated_at") or ts_now)
        sort_ts = float(raw_landed_ts or awaiting_since or t.get("updated_at") or ts_now)
        eligible.append((sort_ts, t))
        age_sec = max(0.0, ts_now - ref_ts)
        oldest_age_sec = max(oldest_age_sec, age_sec)
        if bool(ctx.get("rework_priority")) or int(ctx.get("review_reject_count") or 0) >= 1:
            rework_eligible_count += 1
            oldest_rework_age_sec = max(oldest_rework_age_sec, age_sec)

    # Prioritize freshest landed commits first so new deliveries are never starved behind old tasks
    eligible.sort(key=lambda pair: pair[0], reverse=True)
    oldest_hours = round(oldest_age_sec / 3600.0, 2)
    oldest_rework_hours = round(oldest_rework_age_sec / 3600.0, 2)

    def _fmt_wait(hours: float) -> str:
        if hours < 1.0:
            mins = max(1, int(round(hours * 60.0)))
            return f"{mins} 分钟"
        return f"{hours:g} 小时"

    count = len(eligible)
    if count >= batch_size:
        should_trigger = True
        reason = f"已有 {count} 个任务，达到批量门槛（满 {batch_size} 个可启动）"
    elif count > 0 and oldest_age_sec >= float(max_wait_hours) * 3600.0:
        should_trigger = True
        reason = f"{count} 个任务，最早一项已等 {_fmt_wait(oldest_age_sec / 3600.0)}（满 {_fmt_wait(float(max_wait_hours))}可启动）"
    elif (
        rework_max_wait_hours is not None
        and rework_eligible_count > 0
        and oldest_rework_age_sec >= float(rework_max_wait_hours) * 3600.0
    ):
        should_trigger = True
        reason = (
            f"{count} 个任务（含 {rework_eligible_count} 个返工复审任务），返工项已等 "
            f"{_fmt_wait(oldest_rework_age_sec / 3600.0)}（满 {_fmt_wait(float(rework_max_wait_hours))}快速启动）"
        )
    else:
        should_trigger = False
        if count > 0:
            reason = f"已有 {count} 个任务，满 {batch_size} 个或最早一项等满 {_fmt_wait(float(max_wait_hours))}可启动"
        elif backoff_tasks:
            reason = f"当前没有可复审任务（{len(backoff_tasks)} 个因裁判基础设施故障处于退避等待中）"
        else:
            reason = "当前没有排队任务"
    return {
        "pending_count": count,
        "batch_size": batch_size,
        "max_wait_hours": max_wait_hours,
        "oldest_wait_hours": oldest_hours,
        "should_trigger": should_trigger,
        "reason": reason,
        "task_ids": [str(t.get("task_id") or "") for _, t in eligible],
        "in_progress_task_ids": active_in_progress,
        "manual_excluded_count": len(excluded_manual),
        "manual_task_ids": excluded_manual,
        "policy_exempt_task_ids": excluded_exempt,
        "backoff_count": len(backoff_tasks),
        "backoff_task_ids": backoff_tasks,
        "backoff_details": backoff_details,
        "unclassified_task_ids": unclassified_tasks,
    }


def build_reviewer_command(
    profile: ReviewerProfile,
    *,
    prompt: str,
    schema_path: Path,
    workdir: Path,
    output_file: Path,
    settings_path: Path | None = None,
    registry: ReviewerHarnessRegistry | None = None,
) -> list[str]:
    """Construct the exact read-only non-interactive command via the registered `ReviewerHarness`."""
    reg = registry or profile.registry or get_reviewer_harness_registry()
    harness = reg.get(profile.cli)
    inv = harness.prepare_invocation(
        profile,
        prompt=prompt,
        schema=BATCH_VERDICT_SCHEMA,
        workdir=workdir,
        temp_dir=schema_path.parent,
        schema_path=schema_path,
        output_file=output_file,
        settings_path=settings_path,
    )
    return list(inv.argv)


def _extract_structured_json(raw_text: str) -> dict[str, Any]:
    """Parse JSON verdict directly or unwrap CLI envelope (`structured_output` / `response` / `result`)."""
    try:
        return extract_structured_json_for_schema(raw_text, required_keys=frozenset({"results"}))
    except ValueError as exc:
        msg = str(exc)
        if "empty" in msg:
            raise ValueError("empty reviewer output") from exc
        raise ValueError("reviewer output did not match batch verdict schema") from exc


def _run_reviewer_profile_impl(
    profile: ReviewerProfile,
    *,
    prompt: str,
    workdir: Path,
    cancel_event: threading.Event | None = None,
    registry: ReviewerHarnessRegistry | None = None,
) -> dict[str, Any]:
    """Execute one read-only reviewer CLI synchronously via its `ReviewerHarness` (cancellable via `cancel_event`)."""
    prompt_sha = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]
    run_res = run_readonly_harness_json(
        profile,
        prompt=prompt,
        schema=BATCH_VERDICT_SCHEMA,
        workdir=workdir,
        required_keys=frozenset({"results"}),
        cancel_event=cancel_event,
        registry=registry,
    )
    if run_res.get("cancelled"):
        return {
            "ok": False,
            "cancelled": True,
            "profile": profile.to_dict(),
            "prompt_sha256": prompt_sha,
            "elapsed_s": run_res["elapsed_s"],
            "error": "cancelled",
            "error_info": {"category": "cancelled", "retryable": True, "summary_zh": "复审已中断，将在下次运行自动续传"},
            "payload": None,
        }
    if run_res["ok"]:
        return {
            "ok": True,
            "profile": profile.to_dict(),
            "prompt_sha256": prompt_sha,
            "elapsed_s": run_res["elapsed_s"],
            "error": None,
            "error_info": None,
            "payload": run_res["payload"],
        }
    stderr_text = str(run_res.get("stderr_text") or "")
    stdout_text = str(run_res.get("stdout_text") or "")
    raw_output = str(run_res.get("raw_output") or "")
    if run_res.get("parse_error"):
        combined_out = "\n".join(part for part in (raw_output.strip(), stderr_text.strip()) if part)
        detected_info = classify_reviewer_error(combined_out) if combined_out else None
        if detected_info and (
            bool(detected_info.get("retryable", False))
            or str(detected_info.get("category") or "").strip().lower() in _INFRA_FAILOVER_CATEGORIES
        ):
            raw_err = combined_out[:500]
            err_info = detected_info
        else:
            raw_err = f"invalid JSON verdict: {run_res['parse_error']}"
            err_info = classify_reviewer_error(raw_err)
    elif run_res.get("returncode") not in (None, 0):
        combined_err = "\n".join(part for part in (stderr_text.strip(), stdout_text.strip()) if part)
        err_info = classify_reviewer_error(combined_err or f"exit {run_res['returncode']}")
        raw_err = str(run_res.get("error") or f"exit {run_res['returncode']}")[:500]
    else:
        raw_err = str(run_res.get("error") or "reviewer execution failed")
        err_info = classify_reviewer_error(raw_err)
    return {
        "ok": False,
        "profile": profile.to_dict(),
        "prompt_sha256": prompt_sha,
        "elapsed_s": run_res["elapsed_s"],
        "error": raw_err,
        "error_info": err_info,
        "payload": None,
    }


def run_reviewer_profile(
    profile: ReviewerProfile,
    *,
    prompt: str,
    workdir: Path,
) -> dict[str, Any]:
    """Execute one read-only reviewer CLI synchronously and return an attributed structured envelope."""
    return _run_reviewer_profile_impl(profile, prompt=prompt, workdir=workdir, cancel_event=None)


_ORIGINAL_RUN_REVIEWER_PROFILE = run_reviewer_profile


def _invoke_reviewer_profile(
    profile: ReviewerProfile,
    *,
    prompt: str,
    workdir: Path,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Invoke `run_reviewer_profile`, routing `cancel_event` cleanly without breaking monkeypatched stubs."""
    if cancel_event is not None and run_reviewer_profile is _ORIGINAL_RUN_REVIEWER_PROFILE:
        return _run_reviewer_profile_impl(profile, prompt=prompt, workdir=workdir, cancel_event=cancel_event)
    if cancel_event is not None and cancel_event.is_set():
        return {
            "ok": False,
            "cancelled": True,
            "profile": profile.to_dict(),
            "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16],
            "elapsed_s": 0.0,
            "error": "cancelled",
            "error_info": {"category": "cancelled", "retryable": True, "summary_zh": "复审已中断，将在下次运行自动续传"},
            "payload": None,
        }
    return run_reviewer_profile(profile, prompt=prompt, workdir=workdir)


def _run_profiles_concurrent(
    profiles: Sequence[ReviewerProfile],
    *,
    prompt: str,
    workdir: Path,
) -> list[dict[str, Any]]:
    if len(profiles) <= 1:
        return [run_reviewer_profile(p, prompt=prompt, workdir=workdir) for p in profiles]
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(profiles))) as pool:
        futs = [pool.submit(run_reviewer_profile, p, prompt=prompt, workdir=workdir) for p in profiles]
        return [f.result() for f in futs]


def run_batch_reviewers_parallel(
    profiles: list[ReviewerProfile],
    *,
    prompt: str,
    workdir: Path,
    standby_profiles: dict[str, ReviewerProfile] | dict[str, dict[str, Any]] | Sequence[ReviewerProfile] | Sequence[str] | None = None,
    available_profiles: dict[str, ReviewerProfile] | dict[str, dict[str, Any]] | Sequence[ReviewerProfile] | Sequence[str] | None = None,
    enable_failover: bool = True,
    disabled_profiles: Sequence[str] | set[str] = (),
    author_families: Sequence[str] | set[str] = (),
    allow_same_family_failover: bool = True,
    max_failover_attempts: int | None = None,
) -> list[dict[str, Any]]:
    """Run 1..N heterogeneous reviewer profiles concurrently in read-only mode with optional in-batch failover."""
    initial_runs = _run_profiles_concurrent(profiles, prompt=prompt, workdir=workdir)

    pool_profiles: dict[str, ReviewerProfile] = {}
    for src in (standby_profiles, available_profiles):
        for pid, prof in _normalize_profile_map(src).items():
            pool_profiles.setdefault(pid, prof)

    cap = 2 if max_failover_attempts is None else max(0, int(max_failover_attempts))
    if not enable_failover or cap <= 0 or not pool_profiles:
        return initial_runs

    all_runs: list[dict[str, Any]] = list(initial_runs)
    already_tried: set[str] = {p.profile_id for p in profiles}
    pending_failed_slots: list[dict[str, Any]] = []
    for prof, run in zip(profiles, initial_runs):
        if is_reviewer_infra_error(run):
            err_info = _extract_run_error_info(run)
            pending_failed_slots.append(
                {
                    "failed_profile": prof.profile_id,
                    "origin_profile": prof.profile_id,
                    "error_category": err_info["category"],
                }
            )

    attempts_used = 0
    while pending_failed_slots and attempts_used < cap:
        needed = min(len(pending_failed_slots), cap - attempts_used)
        candidates = select_failover_candidates(
            [s["failed_profile"] for s in pending_failed_slots],
            already_tried,
            available_profiles=pool_profiles,
            disabled_profiles=disabled_profiles,
            author_families=author_families,
            allow_same_family_failover=allow_same_family_failover,
            max_candidates=needed,
        )
        if not candidates:
            break
        paired = list(zip(pending_failed_slots[: len(candidates)], candidates))
        remaining_unpaired = pending_failed_slots[len(candidates) :]
        for _, cand in paired:
            already_tried.add(cand["profile_id"])
        attempts_used += len(paired)

        rep_runs = _run_profiles_concurrent(
            [cand["profile"] for _, cand in paired],
            prompt=prompt,
            workdir=workdir,
        )
        next_failed_slots: list[dict[str, Any]] = []
        for (slot, cand), rep_run in zip(paired, rep_runs):
            rep_ok = bool(rep_run.get("ok") and isinstance(rep_run.get("payload"), dict))
            ev: dict[str, Any] = {
                "task_id": None,
                "failed_profile": slot["failed_profile"],
                "origin_profile": slot["origin_profile"],
                "replacement_profile": cand["profile_id"],
                "replacement_family": cand["family"],
                "trigger_category": slot["error_category"],
                "degraded_same_family": bool(cand["degraded_same_family"]),
                "succeeded": rep_ok,
            }
            if not rep_ok:
                rep_err_info = _extract_run_error_info(rep_run)
                ev["replacement_error_category"] = rep_err_info["category"]
            tagged = dict(rep_run)
            tagged["failover_for"] = slot["origin_profile"]
            tagged["failover_replaced"] = slot["failed_profile"]
            tagged["degraded_same_family"] = bool(cand["degraded_same_family"])
            tagged["failover_events"] = [ev]
            all_runs.append(tagged)
            if not rep_ok and is_reviewer_infra_error(tagged):
                next_failed_slots.append(
                    {
                        "failed_profile": cand["profile_id"],
                        "origin_profile": slot["origin_profile"],
                        "error_category": str(ev.get("replacement_error_category") or "cli_error"),
                    }
                )
        pending_failed_slots = remaining_unpaired + next_failed_slots

    return all_runs


def _landed_commit_sha(pkt: dict[str, Any]) -> str:
    ctx = pkt.get("context") if isinstance(pkt.get("context"), dict) else {}
    summary = ctx.get("completion_summary") if isinstance(ctx.get("completion_summary"), dict) else {}
    commits = (c for c in ctx.get("recent_commits") or [] if isinstance(c, dict))
    return str(summary.get("commit_sha") or pkt.get("commit_sha") or next(commits, {}).get("commit_sha") or "").strip()


def _review_timestamp(review: dict[str, Any] | None) -> float:
    if not review or review.get("infra_retryable"):
        return 0.0
    try:
        timestamp = float(review.get("at") or 0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return timestamp if math.isfinite(timestamp) else 0.0


def _prior_review_sha(pkt: dict[str, Any]) -> str:
    ctx = pkt.get("context") if isinstance(pkt.get("context"), dict) else {}
    if prior := pkt.get("prior_review_sha") or ctx.get("prior_review_sha"):
        return str(prior).strip()
    history = (pkt.get("review_feedback"), ctx.get("review_feedback"),
               ctx.get("last_acceptance_review"), pkt.get("last_acceptance_review"))
    candidates = [
        review for review in history if isinstance(review, dict) and not review.get("infra_retryable")
        and review.get("verdict") in (None, "reject") and review.get("commit_sha")
    ]
    if not candidates:
        return ""
    # Prefer the freshest rejection. Legacy records without timestamps retain
    # feedback-first ordering, including after a failed infrastructure retry.
    latest = max(candidates, key=_review_timestamp)
    return str(latest["commit_sha"]).strip()


def resolve_effective_task_paths(pkt: dict[str, Any], *, workdir: Path | None = None) -> list[str]:
    """Prefer the packet's path evidence, falling back to its landed commit."""
    ctx = pkt.get("context") if isinstance(pkt.get("context"), dict) else {}
    summary = ctx.get("completion_summary") if isinstance(ctx.get("completion_summary"), dict) else {}
    paths: dict[str, None] = {}
    if "changed_files_verified" in pkt:
        return list(finding_scope(pkt))
    sources = (pkt.get("effective_paths"), pkt.get("owned_paths"), pkt.get("changed_files"), summary.get("changed_files"))
    for source in sources:
        if isinstance(source, str):
            source = [source]
        for raw in source or []:
            if path := _normalize_rel_path(raw):
                paths[path] = None
    if not paths:
        for line in str(pkt.get("diff_stat") or "").splitlines():
            raw, separator, _ = line.rpartition("|")
            if separator and (path := _normalize_rel_path(raw)):
                paths[path] = None
    if paths or workdir is None:
        return list(paths)
    sha = _landed_commit_sha(pkt)
    if not sha or sha.startswith("-"):
        return []
    try:
        result = subprocess.run(
            ["git", "-C", str(workdir), "diff-tree", "--no-commit-id", "--name-only", "-r", "-m", "--first-parent", sha],
            capture_output=True, text=True, errors="replace", timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode == 0:
        for raw in result.stdout.splitlines():
            if path := _normalize_rel_path(raw):
                paths[path] = None
    return list(paths)


def _git_commit_stat(workdir: Path, commit_sha: str) -> str:
    if not commit_sha or len(commit_sha) < 7 or commit_sha.startswith("-"):
        return ""
    try:
        proc = subprocess.run(
            ["git", "-C", str(workdir), "show", "--first-parent", "--stat", "--oneline", commit_sha],
            stdin=subprocess.DEVNULL, text=True, errors="replace", capture_output=True, timeout=10, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode != 0:
        return ""
    lines = [l for l in proc.stdout.splitlines() if l.strip()]
    return "\n".join(lines[:35])


def _bounded_git_diff(workdir: Path, args: list[str], limit: int, *, required: bool = False) -> str:
    # Spool git output so even a large patch only occupies the configured budget in memory.
    try:
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as output:
            proc = subprocess.run(
                ["git", "-C", str(workdir), *args], stdin=subprocess.DEVNULL,
                stdout=output, stderr=subprocess.DEVNULL, timeout=5, check=False,
            )
            if proc.returncode and required:
                raise ValidationError("cannot read pinned candidate diff")
            if proc.returncode:
                return ""
            output.seek(0)
            patch = output.read(limit + 1)
    except (OSError, subprocess.TimeoutExpired):
        if required:
            raise
        return ""
    if len(patch) <= limit:
        return patch
    notice = "\n[TRUNCATED]"
    if limit < len(notice):
        return patch[:limit - 1] + "…"
    return patch[:limit - len(notice)].rstrip() + notice


def _prepare_review_diff(pkt: dict[str, Any], workdir: Path, budget: int) -> None:
    """Select one baseline before reading either the stat or the patch."""
    head = _landed_commit_sha(pkt)
    base = str(pkt.get("candidate_base_sha") or pkt.get("base_sha") or "")
    meta = extract_task_rereview_meta(pkt)
    args = ["diff", "--no-ext-diff", "--no-textconv", "--no-color"]
    pkt.pop("rereview_path_diff", None)
    if is_scope_locked(meta) and not budget:
        budget = 6000
    if _review_round(meta) != "R1":
        prior = meta["prior_review_sha"]
        reason = meta["rereview_full_fallback_reason"] or _delta_baseline_issue(workdir, prior, head, base)
        if not reason:
            diff_range = f"{prior}..{head}"
            try:
                stat = _bounded_git_diff(workdir, [*args, "--stat", diff_range], 4000, required=True)
                delta = (_bounded_git_diff(workdir, [*args, diff_range], min(budget, 6000), required=True)
                         if budget else "")
            except (OSError, subprocess.TimeoutExpired, ValidationError):
                reason = "could not read the pinned prior-to-head diff"
            else:
                pkt.pop("bounded_diff", None)
                pkt["prior_review_sha"] = prior
                pkt["diff_stat"] = stat or "(empty)"
                pkt["rereview_delta_diff"] = (delta or "(empty)") if budget else ""
                # Older, unfrozen batch reviews also show a bounded excerpt for the
                # latest files. Read it from the same range, even for a multi-commit repair.
                paths = pkt.get("effective_paths")
                if (not is_scope_locked(meta) and paths and delta.endswith("[TRUNCATED]")
                        and budget > len(delta)):
                    pkt["rereview_path_diff"] = _bounded_git_diff(
                        workdir, [*args, diff_range, "--", *paths], budget - len(delta),
                    )
                return
        pkt["rereview_full_fallback_reason"] = reason
        if not base and head and not head.startswith("-"):
            # A landed packet without an explicit candidate base represents one
            # landed commit. Its first parent is the full baseline (except at root).
            base = _bounded_git_diff(workdir, ["rev-parse", "--verify", f"{head}^1"], 80).strip()
            if base:
                pkt["base_sha"] = base
        for key in ("bounded_diff", "rereview_delta_diff", "diff_stat"):
            pkt.pop(key, None)
    if not head or head.startswith("-"):
        return
    if base:
        if base.startswith("-"):
            raise ValidationError("invalid diff base")
        diff_range = f"{base}..{head}"
        pkt["diff_stat"] = _bounded_git_diff(workdir, [*args, "--stat", diff_range], 4000, required=True) or "(empty)"
        if budget:
            pkt["bounded_diff"] = _bounded_git_diff(workdir, [*args, diff_range], budget, required=True)
    else:
        if not pkt.get("diff_stat"):
            pkt["diff_stat"] = _git_commit_stat(workdir, head)
        if budget:
            pkt["bounded_diff"] = _bounded_git_diff(
                workdir, ["show", "--format=", "--first-parent", "--no-ext-diff", "--no-textconv", "--no-color", head],
                budget,
            )


def _cohort_path_cluster(norm_path: str) -> str:
    """Compute a project-agnostic module/directory cluster key from a normalized repo path."""
    parts = [p for p in norm_path.split("/") if p]
    if not parts:
        return "root"
    if len(parts) >= 4 and parts[0] in ("src", "packages", "domains", "services", "libs"):
        return f"{parts[0]}/{parts[1]}/{parts[2]}"
    if len(parts) >= 3 and parts[0] in ("apps", "tests"):
        return f"{parts[0]}/{parts[1]}"
    if len(parts) >= 2:
        return f"{parts[0]}/{parts[1]}"
    return parts[0]


def _task_semantic_bucket(
    pkt: dict[str, Any],
    *,
    semantic_bucket_prefixes: Sequence[str] | None = None,
) -> str:
    """Derive a project-agnostic semantic bucket from task labels or ID prefix.

    When ``semantic_bucket_prefixes`` is explicitly provided (non-empty), matches labels
    starting with those prefixes in configured priority order. Otherwise prioritizes
    ``domain:`` labels and falls back to any non-metadata ``<namespace>:<value>`` label
    (excluding metadata prefixes such as ``env:``, ``priority:``, ``scope:``, ``review:``,
    ``track:``, ``status:``, ``acceptance:``), then the task ID prefix.
    """
    ctx = pkt.get("context") if isinstance(pkt.get("context"), dict) else {}
    raw_labels = list(pkt.get("labels") or []) + list(ctx.get("labels") or [])
    norm_labels = sorted(
        {
            str(lbl).strip().lower()
            for lbl in raw_labels
            if isinstance(lbl, str) and str(lbl).strip()
        }
    )
    explicit_prefixes = _normalize_label_prefixes(semantic_bucket_prefixes)
    if explicit_prefixes:
        for pref in explicit_prefixes:
            matched = [
                lbl
                for lbl in norm_labels
                if lbl.startswith(pref) and (not pref.endswith(":") or lbl[len(pref) :].strip())
            ]
            if matched:
                return matched[0]
    else:
        domain_labels = [
            lbl
            for lbl in norm_labels
            if lbl.startswith("domain:") and lbl.partition(":")[2].strip()
        ]
        if domain_labels:
            return domain_labels[0]
        generic_scoped: list[str] = []
        for lbl in norm_labels:
            if ":" not in lbl:
                continue
            if lbl.startswith(_METADATA_LABEL_PREFIXES):
                continue
            ns, _, val = lbl.partition(":")
            if ns.strip() and val.strip():
                generic_scoped.append(lbl)
        if generic_scoped:
            return generic_scoped[0]
    tid = str(pkt.get("task_id") or "").strip()
    if "-" in tid:
        prefix = tid.split("-", 1)[0].strip().upper()
        if len(prefix) >= 2 and prefix not in ("T", "GH"):
            return f"prefix:{prefix}"
    return ""


def plan_review_cohorts(
    task_packets: list[dict[str, Any]],
    *,
    coalesce_enabled: bool = True,
    max_tasks: int = 3,
    max_paths: int = 16,
    max_prompt_chars: int = 18000,
    semantic_bucket_prefixes: Sequence[str] | None = None,
    fallback_pack_enabled: bool = False,
    fallback_pack_max_paths: int = 5,
) -> list[list[dict[str, Any]]]:
    """Deterministically group related tasks into bounded multi-task review cohorts.

    Project-agnostic affinity rules & safety guardrails:
    - Keeps high-round re-reviews (`review_reject_count >= 2` or `locked_rework_findings`),
      oversized tasks (effective path count > `max_paths` or prompt > `max_prompt_chars`), and
      pathless tasks strictly solo.
    - Merges up to `max_tasks` tasks when the union of effective paths fits `max_paths` AND
      combined task-context chars `<= max_prompt_chars`, prioritized by:
        1. Direct file overlap,
        2. Shared directory/module cluster (`_cohort_path_cluster`),
        3. Same semantic bucket (`domain:*` / configured or generic `<namespace>:<value>` / task prefix)
           for small tasks (`<= 6` paths).
    - Optional fallback packing fits lightweight first-pass tasks into remaining cohort capacity.
    """
    if not task_packets:
        return []
    cap_tasks = max(1, int(max_tasks))
    cap_paths = max(1, int(max_paths))
    cap_chars = max(2000, int(max_prompt_chars))
    if not coalesce_enabled or cap_tasks <= 1 or len(task_packets) <= 1:
        return [[pkt] for pkt in task_packets]

    cohorts: list[dict[str, Any]] = []
    for pkt in task_packets:
        # Batch packing may use the plan as a locality hint even when a
        # delivery is unverified. It cannot narrow review or grant a waiver.
        raw_paths = pkt.get("effective_paths") or pkt.get("owned_paths") or []
        norm_paths = {_normalize_rel_path(str(p)) for p in raw_paths if _normalize_rel_path(str(p))}
        clusters = {_cohort_path_cluster(p) for p in norm_paths}
        bucket = _task_semantic_bucket(pkt, semantic_bucket_prefixes=semantic_bucket_prefixes)
        prompt_chars = len(_format_task_context_markdown(pkt, compact=False))
        rereview_meta = extract_task_rereview_meta(pkt)
        force_solo = (
            _scoped_spec(rereview_meta) is not None
            or not norm_paths
            or len(norm_paths) > cap_paths
            or prompt_chars > cap_chars
            or rereview_meta["review_reject_count"] >= 2
            or bool(rereview_meta["locked_rework_findings"])
        )
        if force_solo:
            cohorts.append(
                {
                    "packets": [pkt],
                    "paths": set(norm_paths),
                    "clusters": set(clusters),
                    "bucket": bucket,
                    "chars": prompt_chars,
                    "max_single_paths": len(norm_paths),
                    "sealed": True,
                }
            )
            continue

        best_idx = -1
        best_score = 0
        for idx, coh in enumerate(cohorts):
            if coh["sealed"] or len(coh["packets"]) >= cap_tasks:
                continue
            union_paths = coh["paths"] | norm_paths
            if len(union_paths) > cap_paths:
                continue
            if coh["chars"] + prompt_chars > cap_chars:
                continue
            file_overlap = len(coh["paths"] & norm_paths)
            cluster_overlap = len(coh["clusters"] & clusters)
            same_small_bucket = bool(
                bucket
                and bucket == coh["bucket"]
                and len(norm_paths) <= 6
                and coh["max_single_paths"] <= 6
            )
            score = file_overlap * 100 + cluster_overlap * 30 + (10 if same_small_bucket else 0)
            if score > best_score:
                best_score = score
                best_idx = idx
            elif (
                best_idx < 0 and fallback_pack_enabled
                and len(norm_paths) <= fallback_pack_max_paths
                and rereview_meta["review_reject_count"] == 0
                and coh["max_single_paths"] <= fallback_pack_max_paths
            ):
                best_idx = idx

        if best_idx >= 0:
            coh = cohorts[best_idx]
            coh["packets"].append(pkt)
            coh["paths"].update(norm_paths)
            coh["clusters"].update(clusters)
            coh["chars"] += prompt_chars
            coh["max_single_paths"] = max(coh["max_single_paths"], len(norm_paths))
        else:
            cohorts.append(
                {
                    "packets": [pkt],
                    "paths": set(norm_paths),
                    "clusters": set(clusters),
                    "bucket": bucket,
                    "chars": prompt_chars,
                    "max_single_paths": len(norm_paths),
                    "sealed": False,
                }
            )

    return [coh["packets"] for coh in cohorts]


def _aggregate_profile_runs(
    used_profiles: Sequence[ReviewerProfile],
    raw_by_profile: dict[str, list[tuple[str, dict[str, Any]]]],
    primary_tasks_by_profile: dict[str, set[str]],
    failover_events_by_profile: dict[str, list[dict[str, Any]]],
    task_failover_map_by_profile: dict[str, dict[str, dict[str, Any]]],
    *,
    filter_task_id: str | None = None,
) -> list[dict[str, Any]]:
    """Aggregate per-(profile, task) run envelopes into reviewer-attributed payloads."""
    aggregated: list[dict[str, Any]] = []
    for prof in used_profiles:
        all_task_runs = raw_by_profile.get(prof.profile_id) or []
        task_runs = (
            [(tid, run) for tid, run in all_task_runs if tid == filter_task_id]
            if filter_task_id is not None
            else list(all_task_runs)
        )
        if not task_runs:
            continue
        results: list[dict[str, Any]] = []
        proposals: list[dict[str, Any]] = []
        task_errors: list[str] = []
        task_error_map: dict[str, dict[str, Any]] = {}
        unique_summaries: list[str] = []
        quota_reset = None
        total_elapsed = 0.0
        prompt_shas: list[str] = []
        full_fo_map = task_failover_map_by_profile.get(prof.profile_id) or {}
        if filter_task_id is not None:
            prof_task_fo_map = (
                {filter_task_id: full_fo_map[filter_task_id]} if filter_task_id in full_fo_map else {}
            )
            prof_failover_events = [
                ev
                for ev in (failover_events_by_profile.get(prof.profile_id) or [])
                if str(ev.get("task_id") or "") == filter_task_id
            ]
        else:
            prof_task_fo_map = dict(full_fo_map)
            prof_failover_events = list(failover_events_by_profile.get(prof.profile_id) or [])

        for tid, run in task_runs:
            total_elapsed = max(total_elapsed, float(run.get("elapsed_s") or 0.0))
            if run.get("prompt_sha256"):
                prompt_shas.append(str(run["prompt_sha256"]))
            if run.get("ok") and isinstance(run.get("payload"), dict):
                results.extend(run["payload"].get("results") or [])
                proposals.extend(run["payload"].get("out_of_scope_proposals") or [])
            else:
                raw_err = str(run.get("error") or "reviewer failed")
                info = (
                    run.get("error_info")
                    if isinstance(run.get("error_info"), dict)
                    and "category" in run["error_info"]
                    and "summary_zh" in run["error_info"]
                    else classify_reviewer_error(raw_err)
                )
                clean_entry: dict[str, Any] = {
                    "category": str(info.get("category") or "cli_error"),
                    "retryable": bool(info.get("retryable", False)),
                    "summary_zh": str(info.get("summary_zh") or "裁判 CLI 执行异常（非代码缺陷）"),
                }
                if tid in prof_task_fo_map:
                    clean_entry["is_failover"] = True
                task_error_map[tid] = clean_entry
                if clean_entry["category"] == "quota_exhausted":
                    reset = _QUOTA_RESET_DURATION_RE.search(raw_err)
                    if reset and any(reset.groups()):
                        quota_reset = reset.group().strip()
                task_errors.append(f"{tid}: {clean_entry['summary_zh']}")
                if clean_entry["summary_zh"] not in unique_summaries:
                    unique_summaries.append(clean_entry["summary_zh"])
        ok_any = len(results) > 0
        agg_error_info: dict[str, Any] | None = None
        if not ok_any and task_error_map:
            first_err = next(iter(task_error_map.values()))
            agg_error_info = {
                "category": first_err["category"],
                "retryable": all(e["retryable"] for e in task_error_map.values()),
                "summary_zh": "；".join(unique_summaries),
            }
        entry: dict[str, Any] = {
            "ok": ok_any,
            "profile": prof.to_dict(),
            "prompt_sha256": ",".join(prompt_shas[:4]),
            "elapsed_s": round(total_elapsed, 2),
            "error": "；".join(unique_summaries) if (not ok_any and unique_summaries) else None,
            "error_info": agg_error_info,
            "task_errors": task_errors,
            "task_error_map": task_error_map,
            "payload": {"results": results, "out_of_scope_proposals": proposals} if ok_any else None,
        }
        if not ok_any and any(e["category"] == "quota_exhausted" for e in task_error_map.values()):
            entry["error_category"] = "quota_exhausted"
            if quota_reset:
                entry["error"] = f"{entry['error']} ({quota_reset})"
        skipped = {tid: run["short_circuited_profiles"] for tid, run in task_runs if run.get("short_circuited_profiles")}
        if skipped:
            entry["short_circuited_profiles"] = skipped
        routed_same_tids = [
            tid for tid, run in task_runs
            if run.get("ok") and run.get("routed_same_family")
        ]
        if routed_same_tids:
            entry["routed_same_family_tasks"] = routed_same_tids
            entry["degraded_same_family"] = True
        if prof_failover_events:
            entry["failover_events"] = list(prof_failover_events)
            entry["task_failover_map"] = dict(prof_task_fo_map)
            entry["degraded_same_family"] = bool(entry.get("degraded_same_family")) or any(
                bool(ev.get("degraded_same_family")) for ev in prof_failover_events
            )
            is_primary_here = (
                filter_task_id in primary_tasks_by_profile.get(prof.profile_id, set())
                if filter_task_id is not None
                else bool(primary_tasks_by_profile.get(prof.profile_id))
            )
            if not is_primary_here:
                entry["failover_for"] = str(prof_failover_events[0].get("origin_profile") or "")
        aggregated.append(entry)
    return aggregated


def run_per_task_reviewers_parallel(
    profiles: list[ReviewerProfile],
    *,
    project_id: str,
    task_packets: list[dict[str, Any]],
    workdir: Path,
    profiles_by_task: dict[str, list[ReviewerProfile]] | None = None,
    project_rubric_notes: list[str] | None = None,
    rubric_file_content: str | None = None,
    max_workers: int = 6,
    available_profiles: dict[str, ReviewerProfile] | dict[str, dict[str, Any]] | Sequence[ReviewerProfile] | Sequence[str] | None = None,
    standby_profiles: dict[str, ReviewerProfile] | dict[str, dict[str, Any]] | Sequence[ReviewerProfile] | Sequence[str] | None = None,
    enable_failover: bool = True,
    disabled_profiles: Sequence[str] | set[str] = (),
    author_families_by_task: dict[str, str | Sequence[str]] | None = None,
    allow_same_family_failover: bool = True,
    max_failover_attempts: int | None = None,
    coalesce_enabled: bool = False,
    coalesce_max_tasks: int = 3,
    coalesce_max_paths: int = 16,
    coalesce_max_prompt_chars: int = 18000,
    semantic_bucket_prefixes: Sequence[str] | None = None,
    mechanical_checks: Sequence[dict[str, Any]] | None = None,
    max_transient_retries: int = 0,
    transient_retry_delay_sec: float = 3.0,
    initial_slot_runs: dict[str, dict[str, dict[str, Any]]] | None = None,
    on_reviewer_call: Callable[[], Any] | None = None,
    on_slot_complete: Callable[[str, str, str, dict[str, Any]], None] | None = None,
    on_task_complete: Callable[[str, list[dict[str, Any]], list[str] | None], None] | None = None,
    cancel_event: threading.Event | None = None,
    cohort_plan_out: list[dict[str, Any]] | None = None,
    execution_mode: str = "parallel",
    coalesce_fallback_pack: bool = False,
    coalesce_fallback_max_paths: int = 5,
    precompute_diff_max_chars: int = 0,
    min_reject_confidence: float = 0.75,
    cooldown_store: Any | None = None,
    cooldown_ttl_sec: float = 1800.0,
    cooldown_max_ttl_sec: float = 43200.0,
    allow_partial_pass: bool | None = None,
    min_valid_reviewers: int = 1,
    escalating_preferred_order: Sequence[str] | None = None,
    author_model_review_prompts: dict[str, str] | None = None,
    deadline_monotonic: float | None = None,
    per_attempt_timeout_cap_sec: float | None = None,
    first_pass: FirstPassPlan | None = None,
) -> list[dict[str, Any]]:
    """Run event-driven concurrent read-only reviews with optional smart cohort coalescing,
    checkpoint resume, zero-barrier immediate failover, in-run circuit breaker, transient retry,
    and per-task incremental completion callbacks. In escalating mode, the first unresolved
    primary can settle a grounded rejection before the remaining primaries start.
    """
    enriched_packets: list[dict[str, Any]] = []
    packet_by_id: dict[str, dict[str, Any]] = {}
    for pkt in task_packets:
        pkt_copy = dict(pkt)
        pkt_copy["effective_paths"] = resolve_effective_task_paths(pkt_copy, workdir=workdir)
        _prepare_review_diff(pkt_copy, workdir, max(0, precompute_diff_max_chars))
        if not pkt_copy["effective_paths"]:
            pkt_copy["effective_paths"] = resolve_effective_task_paths(pkt_copy)
        enriched_packets.append(pkt_copy)
        packet_by_id[str(pkt_copy.get("task_id") or "")] = pkt_copy

    author_fams_by_task: dict[str, tuple[str, ...]] = {}
    for pkt_copy in enriched_packets:
        tid = str(pkt_copy.get("task_id") or "")
        raw_fams: list[str] = []
        if isinstance(author_families_by_task, dict) and tid in author_families_by_task:
            val = author_families_by_task[tid]
            if isinstance(val, str):
                raw_fams.append(val)
            else:
                raw_fams.extend(str(x) for x in val)
        if pkt_copy.get("author_family"):
            raw_fams.append(str(pkt_copy["author_family"]))
        norm_fams: list[str] = []
        for rf in raw_fams:
            s = str(rf or "").strip().lower()
            if not s:
                continue
            nf = canonical_family(s)
            if nf not in norm_fams:
                norm_fams.append(nf)
        author_fams_by_task[tid] = tuple(norm_fams)

    profile_map: dict[str, ReviewerProfile] = {p.profile_id: p for p in profiles}
    tried_by_task: dict[str, set[str]] = {}
    primary_tasks_by_profile: dict[str, set[str]] = {}
    expected_primary_by_task: dict[str, list[str]] = {}
    for pkt_copy in enriched_packets:
        tid = str(pkt_copy.get("task_id") or "")
        task_profs = (profiles_by_task.get(tid) if profiles_by_task else None) or profiles
        tried_by_task.setdefault(tid, set())
        expected_primary_by_task[tid] = [p.profile_id for p in task_profs]
        for prof in task_profs:
            profile_map.setdefault(prof.profile_id, prof)
            tried_by_task[tid].add(prof.profile_id)
            primary_tasks_by_profile.setdefault(prof.profile_id, set()).add(tid)

    # Build standby pool only from explicitly supplied standby/available profiles
    # (or unused profiles from `profiles` when `profiles_by_task` routes a subset per task),
    # preserving 100% backward compatibility with callers passing only fixed profiles.
    pool_profiles: dict[str, ReviewerProfile] = {}
    for src in (standby_profiles, available_profiles):
        for pid, prof in _normalize_profile_map(src, fallback_catalog=profile_map or None).items():
            pool_profiles.setdefault(pid, prof)
    if profiles_by_task is not None:
        for prof in profiles:
            pool_profiles.setdefault(prof.profile_id, prof)

    used_profiles: list[ReviewerProfile] = list(profile_map.values())
    raw_by_profile: dict[str, list[tuple[str, dict[str, Any]]]] = {p.profile_id: [] for p in used_profiles}
    failover_events_by_profile: dict[str, list[dict[str, Any]]] = {}
    task_failover_map_by_profile: dict[str, dict[str, dict[str, Any]]] = {}

    def _ensure_profile_registered(prof: ReviewerProfile) -> None:
        if prof.profile_id not in profile_map:
            profile_map[prof.profile_id] = prof
            used_profiles.append(prof)
            raw_by_profile[prof.profile_id] = []
        elif prof.profile_id not in raw_by_profile:
            raw_by_profile[prof.profile_id] = []

    def _profile_from_run_dict(pid_key: str, run_dict: dict[str, Any]) -> ReviewerProfile:
        if pid_key in profile_map:
            return profile_map[pid_key]
        if pid_key in pool_profiles:
            return pool_profiles[pid_key]
        p_info = run_dict.get("profile") if isinstance(run_dict.get("profile"), dict) else {}
        parsed = ReviewerProfile.from_dict(pid_key, p_info)
        if parsed is not None:
            return parsed
        return ReviewerProfile(
            profile_id=str(p_info.get("id") or pid_key),
            cli=str(p_info.get("cli") or "antigravity"),
            model=str(p_info.get("model") or pid_key),
            effort=str(p_info.get("effort") or "high"),
            timeout_sec=int(p_info.get("timeout_sec") or 600),
            family=str(p_info.get("family") or ""),
        )

    # Restore valid pre-loaded checkpoints BEFORE planning cohorts so completed slots are never re-run.
    unresolved_slots: dict[str, int] = {str(p.get("task_id") or ""): 0 for p in enriched_packets}
    valid_results_by_task: dict[str, int] = {str(p.get("task_id") or ""): 0 for p in enriched_packets}
    deferred_same_family_failover: dict[str, dict[str, str]] = {}
    pending_by_task: dict[str, list[str]] = {}
    deferred_secondary_by_task: dict[str, list[str]] = {}
    completed_tasks_notified: set[str] = set()

    def _notify_task_if_complete(tid: str) -> None:
        if on_task_complete is None or tid in completed_tasks_notified:
            return
        if cancel_event is not None and cancel_event.is_set():
            return
        if unresolved_slots.get(tid, 0) != 0:
            return
        completed_tasks_notified.add(tid)
        task_runs = _aggregate_profile_runs(
            used_profiles,
            raw_by_profile,
            primary_tasks_by_profile,
            failover_events_by_profile,
            task_failover_map_by_profile,
            filter_task_id=tid,
        )
        eff_map = resolve_effective_expected_reviewers({tid: expected_primary_by_task.get(tid, [])}, task_runs)
        eff_for_tid = eff_map.get(tid) if isinstance(eff_map, dict) else None
        on_task_complete(tid, task_runs, eff_for_tid)

    for pkt_copy in enriched_packets:
        tid = str(pkt_copy.get("task_id") or "")
        cached_for_tid = initial_slot_runs.get(tid) if isinstance(initial_slot_runs, dict) else None
        task_profs = (profiles_by_task.get(tid) if profiles_by_task else None) or profiles
        pending: list[str] = []
        cached_skips: list[tuple[dict[str, Any], list[str]]] = []
        for prof in task_profs:
            matched_cached: tuple[str, dict[str, Any]] | None = None
            if isinstance(cached_for_tid, dict):
                direct = cached_for_tid.get(prof.profile_id)
                if isinstance(direct, dict) and isinstance(direct.get("run"), dict) and direct["run"].get("ok"):
                    matched_cached = (prof.profile_id, direct)
                else:
                    for c_pid, c_entry in cached_for_tid.items():
                        if (
                            isinstance(c_entry, dict)
                            and str(c_entry.get("origin_profile") or "") == prof.profile_id
                            and isinstance(c_entry.get("run"), dict)
                            and c_entry["run"].get("ok")
                        ):
                            matched_cached = (str(c_pid), c_entry)
                            break
            if matched_cached is not None and any(
                _incomplete_checklist(item, extract_task_rereview_meta(pkt_copy), min_reject_confidence)
                for item in matched_cached[1]["run"]["payload"]["results"]
            ):
                matched_cached = None
            if matched_cached is not None:
                c_pid, c_entry = matched_cached
                c_run = dict(c_entry["run"])
                c_run["resumed_from_checkpoint"] = True
                skipped = c_run.pop("short_circuited_profiles", [])
                if skipped and execution_mode == "escalating" and _has_blocking_reject(
                    c_run["payload"]["results"], pkt_copy, min_reject_confidence,
                ):
                    cached_skips.append((c_run, skipped))
                c_prof = _profile_from_run_dict(c_pid, c_run)
                _ensure_profile_registered(c_prof)
                raw_by_profile[c_pid].append((tid, c_run))
                tried_by_task[tid].add(c_pid)
                valid_results_by_task[tid] = valid_results_by_task.get(tid, 0) + 1
                if c_pid != prof.profile_id:
                    saved_ev = c_run.get("failover_event") if isinstance(c_run.get("failover_event"), dict) else None
                    ev = dict(saved_ev) if saved_ev else {
                        "task_id": tid,
                        "failed_profile": prof.profile_id,
                        "origin_profile": prof.profile_id,
                        "replacement_profile": c_pid,
                        "replacement_family": c_prof.resolved_family(),
                        "trigger_category": "resumed_failover",
                        "degraded_same_family": c_prof.resolved_family() in author_fams_by_task.get(tid, ()),
                        "succeeded": True,
                    }
                    ev["task_id"] = tid
                    ev["succeeded"] = True
                    failover_events_by_profile.setdefault(c_pid, []).append(ev)
                    task_failover_map_by_profile.setdefault(c_pid, {})[tid] = ev
            else:
                pending.append(prof.profile_id)
        for c_run, skipped in cached_skips:
            c_run["short_circuited_profiles"] = [pid for pid in pending if pid in skipped]
            pending = [pid for pid in pending if pid not in skipped]
        unresolved_slots[tid] = len(pending)
        if execution_mode == "escalating" and len(pending) >= 2:
            if escalating_preferred_order:
                order_rank = {str(pid).strip(): idx for idx, pid in enumerate(escalating_preferred_order)}
                pending = sorted(pending, key=lambda pid: (order_rank.get(pid, len(order_rank)), pending.index(pid)))
            deferred_secondary_by_task[tid] = pending[1:]
            pending = pending[:1]
        if pending:
            pending_by_task[tid] = pending

    # Settle any tasks that were 100% restored from local checkpoints immediately!
    for pkt_copy in enriched_packets:
        tid = str(pkt_copy.get("task_id") or "")
        if unresolved_slots.get(tid, 0) == 0:
            _notify_task_if_complete(tid)

    # Plan cohorts per reviewer profile for remaining unresolved work
    ready_queue: list[dict[str, Any]] = []

    def _queue_primary_cohort(pid: str, tids: list[str]) -> None:
        if cohort_plan_out is not None:
            cohort_plan_out.append({"profile_id": pid, "task_ids": list(tids)})
        ready_queue.append({
            "profile": profile_map[pid], "task_ids": tids,
            "origins": {tid: pid for tid in tids}, "failover_meta": {},
            "retry_count": 0, "split_from_cohort": False, "ready_at": 0.0,
        })

    def _enqueue_primaries(by_task: dict[str, list[str]]) -> None:
        if not coalesce_enabled or coalesce_max_tasks <= 1:
            for tid, pids in by_task.items():
                for pid in pids:
                    _queue_primary_cohort(pid, [tid])
            return
        by_profile: dict[str, list[dict[str, Any]]] = {}
        for tid, pids in by_task.items():
            for pid in pids:
                by_profile.setdefault(pid, []).append(packet_by_id[tid])
        for pid in profile_map:
            if pid not in by_profile:
                continue
            for cohort in plan_review_cohorts(
                by_profile[pid], max_tasks=coalesce_max_tasks, max_paths=coalesce_max_paths,
                max_prompt_chars=coalesce_max_prompt_chars, semantic_bucket_prefixes=semantic_bucket_prefixes,
                fallback_pack_enabled=coalesce_fallback_pack, fallback_pack_max_paths=coalesce_fallback_max_paths,
            ):
                _queue_primary_cohort(pid, [str(p.get("task_id") or "") for p in cohort])

    _enqueue_primaries(pending_by_task)
    released_by_task: dict[str, list[str]] = {}

    if not ready_queue:
        return _aggregate_profile_runs(
            used_profiles,
            raw_by_profile,
            primary_tasks_by_profile,
            failover_events_by_profile,
            task_failover_map_by_profile,
        )

    prompt_cache: dict[tuple[str, ...], str] = {}

    def _build_job_prompt(coh_tids: list[str]) -> str:
        key = tuple(coh_tids)
        cached = prompt_cache.get(key)
        if cached is not None:
            return cached
        p = build_batch_acceptance_prompt(
            project_id,
            [packet_by_id[t] for t in coh_tids if t in packet_by_id],
            batch_context_packets=enriched_packets,
            project_rubric_notes=project_rubric_notes,
            rubric_file_content=rubric_file_content,
            mechanical_checks=mechanical_checks,
            semantic_bucket_prefixes=semantic_bucket_prefixes,
            author_model_review_prompts=author_model_review_prompts,
            min_reject_confidence=min_reject_confidence,
        )
        prompt_cache[key] = p
        return p

    per_task_budget = max(2, len(pool_profiles))
    default_cap = min(128, max(16, per_task_budget * max(1, len(enriched_packets))))
    cap = default_cap if max_failover_attempts is None else max(0, int(max_failover_attempts))
    attempts_used = 0
    retry_limit = max(0, int(max_transient_retries))
    retry_delay = max(0.0, float(transient_retry_delay_sec))
    base_disabled = {str(x).strip() for x in disabled_profiles if str(x).strip()}
    circuit_broken: dict[str, tuple[str, dict[str, Any]]] = {}
    defer_same_family = bool(
        allow_same_family_failover
        and allow_partial_pass is True
        and max(1, int(min_valid_reviewers)) <= 1
    )

    delayed_queue: list[dict[str, Any]] = []
    in_flight: dict[concurrent.futures.Future[dict[str, Any]], dict[str, Any]] = {}

    def _pick_failover_candidate(
        tid: str,
        failed_profile: str,
        *,
        allow_same_family: bool,
    ) -> dict[str, Any] | None:
        cands = select_failover_candidates(
            [failed_profile],
            tried_by_task.setdefault(tid, set()),
            available_profiles=pool_profiles,
            disabled_profiles=base_disabled | set(circuit_broken.keys()),
            author_families=author_fams_by_task.get(tid, ()),
            allow_same_family_failover=allow_same_family,
        )
        if cands and cooldown_store is not None:
            cooling = set(cooldown_store.active_cooldowns())
            cands = [c for c in cands if c["profile_id"] not in cooling] or cands
        return cands[0] if cands else None

    def _schedule_failover_candidate(
        tid: str,
        cand: dict[str, Any],
        *,
        failed_profile: str,
        origin_profile: str,
        error_category: str,
    ) -> None:
        nonlocal attempts_used
        rep_prof: ReviewerProfile = cand["profile"]
        _ensure_profile_registered(rep_prof)
        tried_by_task[tid].add(rep_prof.profile_id)
        attempts_used += 1
        ready_queue.append(
            {
                "profile": rep_prof,
                "task_ids": [tid],
                "origins": {tid: origin_profile},
                "failover_meta": {
                    tid: {
                        "failed_profile": failed_profile,
                        "origin_profile": origin_profile,
                        "replacement_family": cand["family"],
                        "trigger_category": error_category,
                        "degraded_same_family": bool(cand["degraded_same_family"]),
                    }
                },
                "retry_count": 0,
                "split_from_cohort": False,
                "ready_at": 0.0,
            }
        )

    def _finalize_slot_or_trigger_same_family(tid: str) -> None:
        unresolved_slots[tid] = max(0, unresolved_slots.get(tid, 1) - 1)
        if (
            unresolved_slots[tid] == 0
            and valid_results_by_task.get(tid, 0) == 0
            and tid in deferred_same_family_failover
            and enable_failover
            and cap > 0
            and attempts_used < cap
            and pool_profiles
            and not (cancel_event is not None and cancel_event.is_set())
        ):
            saved = deferred_same_family_failover.pop(tid)
            cand = _pick_failover_candidate(tid, saved["failed_profile"], allow_same_family=True)
            if cand is not None:
                unresolved_slots[tid] = 1
                _schedule_failover_candidate(
                    tid,
                    cand,
                    failed_profile=saved["failed_profile"],
                    origin_profile=saved["origin_profile"],
                    error_category=saved["error_category"],
                )
                return
        if unresolved_slots[tid] == 0:
            deferred_same_family_failover.pop(tid, None)
        _notify_task_if_complete(tid)

    def _enqueue_failover_or_finalize(
        tid: str,
        *,
        failed_profile: str,
        origin_profile: str,
        error_category: str,
    ) -> None:
        if (
            enable_failover
            and cap > 0
            and attempts_used < cap
            and pool_profiles
            and not (cancel_event is not None and cancel_event.is_set())
        ):
            # 1. Always prefer a cross-family heterogeneous standby immediately.
            cross_cand = _pick_failover_candidate(tid, failed_profile, allow_same_family=False)
            if cross_cand is not None:
                _schedule_failover_candidate(
                    tid,
                    cross_cand,
                    failed_profile=failed_profile,
                    origin_profile=origin_profile,
                    error_category=error_category,
                )
                return
            # 2. Only consider same-family fallback when no cross-family standby exists.
            if allow_same_family_failover:
                same_cand = _pick_failover_candidate(tid, failed_profile, allow_same_family=True)
                if same_cand is not None:
                    if not defer_same_family:
                        _schedule_failover_candidate(
                            tid,
                            same_cand,
                            failed_profile=failed_profile,
                            origin_profile=origin_profile,
                            error_category=error_category,
                        )
                        return
                    remaining_other = max(0, unresolved_slots.get(tid, 1) - 1)
                    if valid_results_by_task.get(tid, 0) > 0:
                        deferred_same_family_failover.pop(tid, None)
                        unresolved_slots[tid] = remaining_other
                        _notify_task_if_complete(tid)
                        return
                    if remaining_other > 0:
                        deferred_same_family_failover.setdefault(
                            tid,
                            {
                                "failed_profile": failed_profile,
                                "origin_profile": origin_profile,
                                "error_category": error_category,
                            },
                        )
                        unresolved_slots[tid] = remaining_other
                        return
                    deferred_same_family_failover.pop(tid, None)
                    _schedule_failover_candidate(
                        tid,
                        same_cand,
                        failed_profile=failed_profile,
                        origin_profile=origin_profile,
                        error_category=error_category,
                    )
                    return
        _finalize_slot_or_trigger_same_family(tid)

    def _record_task_failure(
        job: dict[str, Any],
        tid: str,
        run: dict[str, Any],
        err_info: dict[str, Any],
        *,
        allow_failover: bool,
    ) -> None:
        pid_key = job["profile"].profile_id
        _ensure_profile_registered(job["profile"])
        raw_by_profile[pid_key].append((tid, run))
        if tid in deferred_secondary_by_task:
            released_by_task[tid] = deferred_secondary_by_task.pop(tid)
        fo_meta = (job.get("failover_meta") or {}).get(tid)
        if isinstance(fo_meta, dict):
            ev = {
                "task_id": tid,
                "failed_profile": fo_meta["failed_profile"],
                "origin_profile": fo_meta["origin_profile"],
                "replacement_profile": pid_key,
                "replacement_family": fo_meta["replacement_family"],
                "trigger_category": fo_meta["trigger_category"],
                "degraded_same_family": bool(fo_meta["degraded_same_family"]),
                "succeeded": False,
                "replacement_error_category": err_info["category"],
            }
            failover_events_by_profile.setdefault(pid_key, []).append(ev)
            task_failover_map_by_profile.setdefault(pid_key, {})[tid] = ev
        if allow_failover and (is_reviewer_infra_error(run) or err_info.get("category") == "cli_error"):
            _enqueue_failover_or_finalize(
                tid,
                failed_profile=pid_key,
                origin_profile=str((job.get("origins") or {}).get(tid) or pid_key),
                error_category=str(err_info.get("category") or "cli_error"),
            )
        else:
            _finalize_slot_or_trigger_same_family(tid)

    def _handle_completed_job(job: dict[str, Any], run: dict[str, Any]) -> None:
        if run.get("cancelled"):
            return
        prof: ReviewerProfile = job["profile"]
        pid_key = prof.profile_id
        coh_tids: list[str] = list(job["task_ids"])
        _ensure_profile_registered(prof)

        if run.get("ok") and isinstance(run.get("payload"), dict):
            payload = run["payload"]
            res_list = payload.get("results") if isinstance(payload.get("results"), list) else []
            by_tid: dict[str, list[dict[str, Any]]] = {}
            for item in res_list:
                if isinstance(item, dict):
                    item_tid = str(item.get("task_id") or "").strip()
                    if item_tid:
                        by_tid.setdefault(item_tid, []).append(item)
            raw_props = payload.get("out_of_scope_proposals") if isinstance(payload.get("out_of_scope_proposals"), list) else []
            unscoped_attached = False
            for tid in coh_tids:
                tid_results = by_tid.get(tid) or []
                incomplete = any(
                    _incomplete_checklist(item, extract_task_rereview_meta(packet_by_id[tid]), min_reject_confidence)
                    for item in tid_results
                )
                if tid_results and not incomplete:
                    tid_props = [
                        pr for pr in raw_props
                        if isinstance(pr, dict) and str(pr.get("source_task_id") or "").strip() == tid
                    ]
                    if not unscoped_attached:
                        tid_props.extend(
                            pr for pr in raw_props
                            if isinstance(pr, dict) and not str(pr.get("source_task_id") or "").strip()
                        )
                        unscoped_attached = True
                    single_run: dict[str, Any] = {
                        "ok": True,
                        "profile": dict(run.get("profile") or prof.to_dict()),
                        "prompt_sha256": run.get("prompt_sha256"),
                        "elapsed_s": run.get("elapsed_s"),
                        "error": None,
                        "error_info": None,
                        "payload": {"results": tid_results, "out_of_scope_proposals": tid_props},
                    }
                    if len(coh_tids) > 1:
                        single_run["cohort_task_ids"] = list(coh_tids)
                    fo_meta = (job.get("failover_meta") or {}).get(tid)
                    if isinstance(fo_meta, dict):
                        ev = {
                            "task_id": tid,
                            "failed_profile": fo_meta["failed_profile"],
                            "origin_profile": fo_meta["origin_profile"],
                            "replacement_profile": pid_key,
                            "replacement_family": fo_meta["replacement_family"],
                            "trigger_category": fo_meta["trigger_category"],
                            "degraded_same_family": bool(fo_meta["degraded_same_family"]),
                            "succeeded": True,
                        }
                        failover_events_by_profile.setdefault(pid_key, []).append(ev)
                        task_failover_map_by_profile.setdefault(pid_key, {})[tid] = ev
                        single_run["failover_event"] = ev
                    elif prof.resolved_family() in author_fams_by_task.get(tid, ()):
                        single_run["routed_same_family"] = True
                    deferred = deferred_secondary_by_task.pop(tid, [])
                    if deferred:
                        if _has_blocking_reject(tid_results, packet_by_id[tid], min_reject_confidence):
                            single_run["short_circuited_profiles"] = deferred
                            unresolved_slots[tid] -= len(deferred)
                        else:
                            released_by_task[tid] = deferred
                    raw_by_profile[pid_key].append((tid, single_run))
                    valid_results_by_task[tid] = valid_results_by_task.get(tid, 0) + 1
                    deferred_same_family_failover.pop(tid, None)
                    origin_pid = str((job.get("origins") or {}).get(tid) or pid_key)
                    if on_slot_complete is not None:
                        on_slot_complete(tid, pid_key, origin_pid, single_run)
                    unresolved_slots[tid] = max(0, unresolved_slots.get(tid, 1) - 1)
                    _notify_task_if_complete(tid)
                else:
                    # Missing task verdict inside a cohort -> immediately split & retry solo!
                    if len(coh_tids) > 1 and not (cancel_event is not None and cancel_event.is_set()):
                        ready_queue.append(
                            {
                                "profile": prof,
                                "task_ids": [tid],
                                "origins": {tid: str((job.get("origins") or {}).get(tid) or pid_key)},
                                "failover_meta": {tid: (job.get("failover_meta") or {}).get(tid)},
                                "retry_count": 0,
                                "split_from_cohort": True,
                                "ready_at": 0.0,
                            }
                        )
                    elif job["retry_count"] < retry_limit and not (cancel_event is not None and cancel_event.is_set()):
                        delayed_queue.append(
                            {
                                "profile": prof,
                                "task_ids": [tid],
                                "origins": {tid: str((job.get("origins") or {}).get(tid) or pid_key)},
                                "failover_meta": {tid: (job.get("failover_meta") or {}).get(tid)},
                                "retry_count": job["retry_count"] + 1,
                                "split_from_cohort": bool(job.get("split_from_cohort")),
                                "ready_at": time.monotonic() + retry_delay,
                            }
                        )
                    else:
                        miss_err = (f"reviewer omitted evidence for locked findings in '{tid}'" if incomplete
                                    else f"reviewer omitted task '{tid}' from structured verdict")
                        miss_info = {
                            "category": "cli_error",
                            "retryable": True,
                            "summary_zh": "裁判返回的任务裁决或核销证据不完整，可重试",
                        }
                        miss_run = {
                            "ok": False,
                            "profile": prof.to_dict(),
                            "prompt_sha256": run.get("prompt_sha256"),
                            "elapsed_s": run.get("elapsed_s"),
                            "error": miss_err,
                            "error_info": miss_info,
                            "payload": None,
                        }
                        _record_task_failure(job, tid, miss_run, miss_info, allow_failover=True)
            return

        # Reviewer execution failed (`ok == False`)
        err_info = _extract_run_error_info(run)
        cat = str(err_info.get("category") or "cli_error").strip().lower()
        raw_err_low = str(run.get("error") or "").lower()

        # 1. Multi-task cohort timeout or invalid JSON -> auto split-fallback into solo tasks!
        if (
            len(coh_tids) > 1
            and cat in ("timeout", "cli_error")
            and not (cancel_event is not None and cancel_event.is_set())
        ):
            for tid in coh_tids:
                ready_queue.append(
                    {
                        "profile": prof,
                        "task_ids": [tid],
                        "origins": {tid: str((job.get("origins") or {}).get(tid) or pid_key)},
                        "failover_meta": {tid: (job.get("failover_meta") or {}).get(tid)},
                        "retry_count": 0,
                        "split_from_cohort": True,
                        "ready_at": 0.0,
                    }
                )
            return

        # 2. Quota exhausted or CLI unavailable -> trip in-run circuit breaker & immediately fail over!
        if cat in ("quota_exhausted", "cli_unavailable"):
            if cooldown_store is not None and not run.get("circuit_broken"):
                raw_err_str = str(run.get("error") or cat)
                eff_ttl = (
                    parse_quota_reset_seconds(
                        raw_err_str,
                        default_ttl_sec=cooldown_ttl_sec,
                        max_ttl_sec=cooldown_max_ttl_sec,
                    )
                    if cat == "quota_exhausted"
                    else cooldown_ttl_sec
                )
                cooldown_store.record_cooldown(
                    pid_key, cat, ttl_sec=eff_ttl, reason=raw_err_str[:200],
                )
            circuit_broken.setdefault(pid_key, (str(run.get("error") or cat), err_info))
            for tid in coh_tids:
                _record_task_failure(job, tid, run, err_info, allow_failover=True)
            return

        # 3. Retryable transient error -> short-backoff in-slot retry before failover (when configured).
        # Never re-burn a full reviewer timeout in-slot on a solo task; fail over immediately instead.
        transient_eligible = (
            cat != "timeout"
            and (bool(err_info.get("retryable")) or ("invalid json" in raw_err_low))
        )
        if (
            transient_eligible
            and job["retry_count"] < retry_limit
            and not (cancel_event is not None and cancel_event.is_set())
        ):
            delayed_queue.append(
                {
                    **job,
                    "retry_count": job["retry_count"] + 1,
                    "ready_at": time.monotonic() + retry_delay,
                }
            )
            return

        # 4. Otherwise record failure and trigger immediate zero-barrier hot-standby failover
        for tid in coh_tids:
            _record_task_failure(job, tid, run, err_info, allow_failover=True)

    def _start_job(prof: ReviewerProfile, prompt: str, started: threading.Event) -> dict[str, Any]:
        started.set()
        return _invoke_reviewer_profile(
            attempt_profile(prof, per_attempt_timeout_cap_sec, deadline_monotonic),
            prompt=prompt, workdir=workdir, cancel_event=cancel_event,
        )

    attempts_by_profile: dict[str, int] = {}
    workers = max(1, min(int(max_workers), max(len(ready_queue), len(enriched_packets) * 2)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        while ready_queue or delayed_queue or in_flight or released_by_task:
            if released_by_task:
                _enqueue_primaries(released_by_task)
                released_by_task.clear()
            # Promote any delayed retry jobs whose backoff elapsed
            now_mono = time.monotonic()
            if delayed_queue:
                still_waiting: list[dict[str, Any]] = []
                for dj in delayed_queue:
                    if cancel_event is not None and cancel_event.is_set():
                        continue
                    if dj["ready_at"] <= now_mono:
                        ready_queue.append(dj)
                    else:
                        still_waiting.append(dj)
                delayed_queue = still_waiting

            if cancel_event is not None and cancel_event.is_set():
                ready_queue.clear()
                delayed_queue.clear()

            # Submit up to `workers` concurrent jobs (fast-failing circuit-broken profiles immediately)
            while ready_queue and len(in_flight) < workers:
                if cancel_event is not None and cancel_event.is_set():
                    ready_queue.clear()
                    break
                job = ready_queue.pop(0)
                pid_key = job["profile"].profile_id
                if pid_key in circuit_broken:
                    cb_err, cb_info = circuit_broken[pid_key]
                    fast_fail = {
                        "ok": False,
                        "profile": job["profile"].to_dict(),
                        "prompt_sha256": "",
                        "elapsed_s": 0.0,
                        "error": cb_err,
                        "error_info": dict(cb_info),
                        "payload": None,
                        "circuit_broken": True,
                    }
                    _handle_completed_job(job, fast_fail)
                    continue
                job_prompt = with_diagnostic_role(_build_job_prompt(job["task_ids"]), job, packet_by_id,
                                                  expected_primary_by_task, escalating_preferred_order if execution_mode == "escalating" else ())
                if first_pass:
                    origin = job["origins"][job["task_ids"][0]]
                    job_prompt = first_pass.prompt(origin, job_prompt)
                    attempts_by_profile[pid_key] = attempts_by_profile.get(pid_key, 0) + 1
                # Hand off jobs in queue order before a fast failure can launch a standby.
                started = threading.Event()
                fut = pool.submit(_start_job, job["profile"], job_prompt, started)
                if on_reviewer_call:
                    on_reviewer_call()
                in_flight[fut] = job
                started.wait()

            if released_by_task and len(in_flight) < workers:
                continue
            if in_flight:
                wait_timeout: float | None = None
                if delayed_queue:
                    next_due = min(dj["ready_at"] for dj in delayed_queue)
                    wait_timeout = max(0.01, next_due - time.monotonic())
                elif cancel_event is not None:
                    wait_timeout = 0.25
                done, _ = concurrent.futures.wait(
                    list(in_flight.keys()),
                    timeout=wait_timeout,
                    return_when=concurrent.futures.FIRST_COMPLETED,
                )
                for done_fut in done:
                    job = in_flight.pop(done_fut)
                    run = done_fut.result()
                    _handle_completed_job(job, run)
            elif delayed_queue:
                if cancel_event is not None and cancel_event.is_set():
                    delayed_queue.clear()
                    break
                next_due = min(dj["ready_at"] for dj in delayed_queue)
                sleep_s = max(0.0, next_due - time.monotonic())
                if sleep_s > 0:
                    if cancel_event is not None:
                        cancel_event.wait(timeout=min(sleep_s, 0.25))
                    else:
                        time.sleep(min(sleep_s, 0.25))

    runs = _aggregate_profile_runs(
        used_profiles,
        raw_by_profile,
        primary_tasks_by_profile,
        failover_events_by_profile,
        task_failover_map_by_profile,
    )
    if first_pass:
        for run in runs:
            run["first_pass_attempts"] = attempts_by_profile.get(run["profile"]["id"], 0)
    return runs


def finding_fingerprint(item: dict[str, Any]) -> str:
    path = _normalize_rel_path(item.get("location") or item.get("file") or item.get("path") or "")
    summary = item.get("rule") or item.get("detail") or item.get("summary") or item.get("title") or ""
    return "F-" + sha256_json([path, " ".join(str(summary).casefold().split())])[:16]


def _normalize_rereview_finding(item: Any) -> dict[str, Any] | None:
    """Assign legacy checklist entries an identity before cropping their display text."""
    if isinstance(item, str):
        item = {"detail": item}
    if not isinstance(item, dict):
        return None
    detail = str(item.get("detail") or item.get("summary") or item.get("title") or "").strip()
    raw_loc = str(item.get("location") or item.get("file") or item.get("path") or "").strip()
    if not detail and not raw_loc:
        return None
    return {
        **item,
        "finding_id": item.get("finding_id") or finding_fingerprint(item),
        "severity": str(item.get("severity") or "major").strip().lower(),
        "location": raw_loc,
        "path": _normalize_rel_path(raw_loc),
        "detail": detail,
    }


def extract_task_rereview_meta(pkt: dict[str, Any]) -> dict[str, Any]:
    """Extract normalized re-review round and locked/previous findings metadata from a task packet."""
    ctx = pkt.get("context") if isinstance(pkt.get("context"), dict) else {}

    raw_rej = pkt.get("review_reject_count")
    if raw_rej is None:
        raw_rej = ctx.get("review_reject_count")
    try:
        reject_count = max(0, int(raw_rej)) if raw_rej is not None else 0
    except (TypeError, ValueError):
        reject_count = 0

    raw_lock_rounds = pkt.get("lock_rework_rounds")
    if raw_lock_rounds is None:
        raw_lock_rounds = ctx.get("lock_rework_rounds")
    try:
        lock_rework_rounds = max(0, int(raw_lock_rounds)) if raw_lock_rounds is not None else 0
    except (TypeError, ValueError):
        lock_rework_rounds = 0

    raw_locked = pkt.get("locked_rework_findings")
    if not isinstance(raw_locked, list) or not raw_locked:
        raw_locked = ctx.get("locked_rework_findings")
    locked_findings: list[dict[str, str]] = []
    if isinstance(raw_locked, list):
        for item in raw_locked:
            nf = _normalize_rereview_finding(item)
            if nf is not None:
                locked_findings.append(nf)

    raw_prev: Any = pkt.get("previous_findings")
    if not isinstance(raw_prev, list) or not raw_prev:
        raw_prev = ctx.get("previous_findings")
    if not isinstance(raw_prev, list) or not raw_prev:
        last_rev = ctx.get("last_acceptance_review") if isinstance(ctx.get("last_acceptance_review"), dict) else None
        rev_fb = pkt.get("review_feedback") if isinstance(pkt.get("review_feedback"), dict) else None
        if rev_fb is None:
            rev_fb = ctx.get("review_feedback") if isinstance(ctx.get("review_feedback"), dict) else None
        last_valid = (
            last_rev is not None
            and isinstance(last_rev.get("findings"), list)
            and bool(last_rev["findings"])
            and (last_rev.get("verdict") == "reject" or reject_count >= 1)
        )
        fb_valid = (
            rev_fb is not None
            and isinstance(rev_fb.get("findings"), list)
            and bool(rev_fb["findings"])
        )
        last_at = _review_timestamp(last_rev)
        fb_at = _review_timestamp(rev_fb)
        prefer_fb = fb_valid and (
            not last_valid
            or bool(last_rev and last_rev.get("infra_retryable"))
            or fb_at > last_at
            or (
                rev_fb is not None
                and last_rev is not None
                and rev_fb.get("commit_sha")
                and rev_fb.get("commit_sha") != last_rev.get("commit_sha")
                and fb_at >= last_at
            )
        )
        if prefer_fb:
            raw_prev = rev_fb["findings"]  # type: ignore[index]
        elif last_valid:
            raw_prev = last_rev["findings"]  # type: ignore[index]
        elif fb_valid:
            raw_prev = rev_fb["findings"]  # type: ignore[index]

    previous_findings: list[dict[str, str]] = []
    if isinstance(raw_prev, list):
        for item in raw_prev:
            nf = _normalize_rereview_finding(item)
            if nf is not None:
                previous_findings.append(nf)

    profile = pkt.get("review_profile") or ctx.get("review_profile")
    fallback = pkt.get("rereview_full_fallback_reason") or ctx.get("rereview_full_fallback_reason")
    if not fallback and (pkt.get("substantive_ac_change") or ctx.get("substantive_ac_change")):
        fallback = "substantive AC change"
    closed = set(pkt.get("closed_finding_ids") or ctx.get("closed_finding_ids") or ())
    for review in (pkt.get("review_feedback"), ctx.get("review_feedback"),
                   ctx.get("last_acceptance_review"), pkt.get("last_acceptance_review")):
        if isinstance(review, dict) and not review.get("infra_retryable"):
            closed.update(closed_finding_ids(review.get("locked_finding_statuses") or []))
    meta = {
        "review_profile": profile or "code_strict",
        "review_profile_spec": pkt.get("review_profile_spec", ctx.get("review_profile_spec")),
        **review_file_scope(pkt),
        "closed_finding_ids": sorted(closed),
        "prior_review_sha": _prior_review_sha(pkt),
        "rereview_full_fallback_reason": fallback or "",
        "review_reject_count": reject_count,
        "lock_rework_rounds": lock_rework_rounds,
        "locked_rework_version": ctx.get("locked_rework_version") or pkt.get("locked_rework_version"),
        "locked_rework_findings": [f for f in locked_findings if f["finding_id"] not in closed],
        "previous_findings": [f for f in previous_findings if f["finding_id"] not in closed],
    }
    # A different diff or review route cannot silently close a frozen defect.
    return meta


def _scoped_spec(meta):
    spec = meta.get("review_profile_spec")
    return spec if isinstance(spec, dict) and spec.get("mode") == "scoped_checklist" else None


def _profile_nonblocking(finding, meta):
    if _matches_locked_finding(finding, meta.get("locked_rework_findings") or ()):
        return False
    spec = _scoped_spec(meta)
    severity = str(finding.get("severity") or "").strip().lower()
    if spec and not spec.get("allow_reject_on_major", False) and severity != "blocker":
        return True
    if meta.get("review_profile") == "artifact_integrity" or (spec and spec.get("non_blocking_outside_owned_paths", True)):
        path = _normalize_rel_path(finding.get("location") or "")
        if path and (paths := finding_scope(meta)):
            if finding.get("scope") == "direct_regression" and is_scope_locked(meta):
                anchor = _DELTA_ANCHOR_RE.search(str(finding.get("regression_cause") or ""))
                if anchor and not find_paths_outside_owned([_normalize_rel_path(anchor.group())], paths):
                    return False  # The actual delta is independently verified at settlement.
            return bool(find_paths_outside_owned([path], paths))
    return False


def _review_round(meta: dict[str, Any]) -> str:
    if meta["review_reject_count"] >= 2 or meta.get("lock_rework_rounds", 0) >= 1:
        return "R3+"
    if meta["review_reject_count"] or meta["locked_rework_findings"]:
        return "R2"
    return "R1"


def is_scope_locked(meta: dict[str, Any]) -> bool:
    return bool(meta["locked_rework_findings"]) or _review_round(meta) == "R3+"


def _matches_locked_finding(finding: dict[str, Any], locked: list[dict[str, Any]]) -> str:
    """Return the frozen identity, including when an older reviewer omits its ID.

    Guards against goalpost moving where a reviewer reuses a frozen finding_id for a
    different file path or explicitly labels the item as an out-of-scope edge_case.
    """
    f_scope = str(finding.get("scope") or "").strip().lower()
    if f_scope == "edge_case":
        return ""
    if "regression_cause" in finding and "finding_id" in finding:
        if f_scope != "previous_finding" or not finding["finding_id"]:
            return ""
    f_path = _normalize_rel_path(str(finding.get("location") or finding.get("file") or "").strip())
    for item in locked:
        if finding.get("finding_id") and item.get("finding_id"):
            if finding["finding_id"] == item["finding_id"]:
                i_path = _normalize_rel_path(str(item.get("location") or item.get("file") or "").strip())
                if f_scope and f_scope not in ("previous_finding", item.get("scope")):
                    continue
                if f_path and i_path and f_path != i_path:
                    continue
                return item["finding_id"]
        elif (f_scope in ("", "previous_finding", item.get("scope")) and item.get("location") and item.get("detail")
              and finding_fingerprint(finding) == finding_fingerprint(item)):
            return item.get("finding_id") or finding_fingerprint(item)
    return ""


def _finding_confidence(finding: dict[str, Any]) -> float:
    raw = finding.get("confidence")
    if isinstance(raw, bool):
        return 0.0
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return value if 0 < value <= 1 else 0.0


def blocking_finding_reason(
    finding: dict[str, Any], meta: dict[str, Any], min_confidence: float,
    checks: list[dict[str, Any]] | None = None,
    *,
    single_reviewer_downgrade: bool = False,
) -> str:
    """Return the applicable blocking rule, or an empty string for a non-veto finding."""
    if _profile_nonblocking(finding, meta):
        return ""
    confidence = _finding_confidence(finding)
    severity = str(finding.get("severity") or "").strip().lower()
    location = str(finding.get("location") or "").strip()
    evidence = str(finding.get("evidence_quote") or finding.get("evidence") or "").strip()
    scope = str(finding.get("scope") or "").strip().lower()
    # Unversioned reviewers predate the scope and disposition fields. Preserve
    # their stored verdicts, while requiring both fields on structured reports.
    structured = "finding_id" in finding and "regression_cause" in finding
    legacy = (not scope and not structured and meta.get("review_profile") != "artifact_integrity"
              and ("evidence_quote" not in finding or (not location and checks is None)))
    grounded = (location or evidence) if legacy else (location and evidence)
    if _scoped_spec(meta):
        grounded = location and str(finding.get("evidence_quote") or "").strip()
    if (severity not in ("blocker", "major") or not confidence or confidence < min_confidence
            or not grounded or not str(finding.get("detail") or "").strip()):
        return ""
    supplied_id = finding.get("finding_id")
    retired = meta.get("closed_finding_ids") or ()
    if retired and (supplied_id in retired or finding_fingerprint(finding) in retired):
        return ""
    if not is_scope_locked(meta):
        return "grounded finding"
    locked = meta["locked_rework_findings"]
    fid = _matches_locked_finding(finding, locked)
    if fid:
        if checks is not None:
            matching = [c for c in checks if isinstance(c, dict) and c.get("finding_id") == fid]
            if not matching and (structured or scope == "previous_finding"):
                return ""
            if not all(c.get("status") == "reproducible" and str(c.get("evidence") or "").strip()
                       for c in matching):
                return ""
        return _LOCKED_RULE
    if supplied_id and (
        any(f["finding_id"] == supplied_id for f in locked)
        or (structured and supplied_id != finding_fingerprint(finding))
    ):
        return ""  # A displaced frozen ID cannot qualify through a different veto rule.
    if not location or not evidence:
        return ""
    high_round = _review_round(meta) == "R3+"
    if scope == "direct_regression":
        cause = str(finding.get("regression_cause") or "").strip()
        if not cause:
            return ""
        # New-schema reports bind causality to a specific delta hunk, including
        # when the quoted failure itself lives in a previously unreachable file.
        # Settlement rechecks already merged findings without reviewer dispositions.
        # Their server-assigned fingerprints also exist on older, free-text reports.
        require_anchor = (
            (structured and (checks is not None or not supplied_id))
            or (single_reviewer_downgrade and high_round and severity == "major")
        )
        if require_anchor:
            anchor = _DELTA_ANCHOR_RE.search(cause)
            if not anchor or not re.search(r"\w", cause[:anchor.start()] + cause[anchor.end():]):
                return ""
        return _REGRESSION_RULE
    if severity == "blocker" and scope in ("core_ac", "data_integrity"):
        if scope == "data_integrity":
            return _BLOCKER_RULE
        if high_round:
            if meta.get("review_profile") == "artifact_integrity":
                return _BLOCKER_RULE
            if not structured and checks is None and not meta.get("lock_rework_rounds"):
                return _BLOCKER_RULE  # Legacy core-AC blocker.
        elif "regression_cause" not in finding and not meta.get("prior_review_sha"):
            return _BLOCKER_RULE  # Preserve previously settled, unversioned finding formats.
    return ""


def closed_finding_ids(checks: list[dict[str, Any]]) -> set[str]:
    """A conflicting or evidence-free assessment cannot retire a frozen entry."""
    closed, unresolved = set(), set()
    for check in checks:
        if isinstance(check, dict) and check.get("finding_id"):
            if check.get("status") == "closed" and str(check.get("evidence") or "").strip():
                closed.add(check["finding_id"])
            else:
                unresolved.add(check["finding_id"])
    return closed - unresolved


def _incomplete_checklist(item: dict[str, Any], meta: dict[str, Any], min_confidence: float) -> bool:
    checks = item.get("locked_finding_statuses")
    if checks is None and not meta.get("locked_rework_version"):
        return False  # Older reviewers did not emit dispositions.
    if item.get("verdict") == "needs_human" or any(
        blocking_finding_reason(f, meta, min_confidence, checks)
        for f in item.get("findings") or [] if isinstance(f, dict) and item.get("verdict") == "reject"
    ):
        return False
    closed = closed_finding_ids(checks or [])
    return any(f["finding_id"] not in closed for f in meta["locked_rework_findings"])


def _has_blocking_reject(results: list[dict[str, Any]], pkt: dict[str, Any], min_confidence: float) -> bool:
    meta = extract_task_rereview_meta(pkt)
    return any(
        blocking_finding_reason(finding, meta, min_confidence, item.get("locked_finding_statuses"))
        for item in results if str(item.get("verdict") or "").strip().lower() == "reject"
        and (not pkt.get("task_id") or item.get("task_id") == pkt["task_id"])
        for finding in item.get("findings") or [] if isinstance(finding, dict)
    )


def scope_lock_proposal(tid: str, finding: dict[str, Any]) -> dict[str, Any]:
    """Keep an out-of-scope finding in the P2 report with its evidence and identity."""
    loc = str(finding.get("location") or "").strip()
    norm_path = _normalize_rel_path(loc)
    detail = str(finding.get("detail") or "").strip()
    evidence = str(finding.get("evidence_quote") or "").strip()
    loc_prefix = f"[{loc}] " if loc else ""
    short_title = f"[Re-review P2/{tid}] {loc_prefix}{detail}"[:180]
    detail_parts = [detail]
    if loc:
        detail_parts.append(f"Location: {loc}")
    if evidence:
        detail_parts.append(f"Evidence: {evidence}")
    return {
        "source": str(finding.get("source") or "reviewer"),
        "severity": "P2",
        "title": short_title,
        "file": norm_path,
        "files": [norm_path] if norm_path else [],
        "location": loc,
        "evidence_quote": evidence,
        "detail": "\n".join(detail_parts),
        "task_id": tid,
        "original_severity": str(finding.get("severity") or "major"),
        "scope": str(finding.get("scope") or "edge_case"),
        "finding_id": finding["finding_id"],
        "downgraded_by": "rereview_scope_lock",
    }


def _is_failover_only_run_for_task(run: dict[str, Any], tid: str) -> bool:
    task_fo_map = run.get("task_failover_map")
    if isinstance(task_fo_map, dict):
        return tid in task_fo_map
    return bool(run.get("failover_for")) or bool(run.get("failover_events"))


def _compute_infra_retryable(task_infra_errors: list[dict[str, Any]]) -> bool:
    if not task_infra_errors:
        return False
    if all(bool(e.get("retryable")) for e in task_infra_errors):
        return True
    primary_errors = [e for e in task_infra_errors if not e.get("is_failover")]
    failover_errors = [e for e in task_infra_errors if e.get("is_failover")]
    if (
        primary_errors
        and failover_errors
        and all(bool(e.get("retryable")) for e in primary_errors)
        and all(bool(e.get("retryable")) or e.get("category") == "cli_unavailable" for e in failover_errors)
    ):
        return True
    return False


def merge_batch_verdicts(
    reviewer_runs: list[dict[str, Any]],
    *,
    task_ids: list[str],
    min_reject_confidence: float = 0.75,
    allow_partial_pass: bool = True,
    min_valid_reviewers: int = 1,
    expected_reviewers_by_task: dict[str, list[str]] | None = None,
    task_review_meta: dict[str, dict[str, Any]] | None = None,
    scope_lock_single_reviewer_downgrade: bool = False,
) -> dict[str, Any]:
    """Deterministic Python merger across 1..N reviewer JSON payloads (zero LLM).

    Per-task settlement:
    - Any grounded blocking `reject` (`blocker`/`major` with `confidence >= min_reject_confidence`
      and concrete location/evidence) -> `reject` (veto wins; concatenates attributed findings).
    - A frozen checklist or two prior rejects restrict vetoes to grounded checklist findings,
      causal regressions, and evidenced AC/data-integrity blockers. Report other issues as P2.
    - An ungrounded rejection goes to `needs_human`. Ordinary minor findings in structured
      reports cannot veto or generate follow-ups.
    - Zero valid verdicts (`len(entries) == 0`) -> ALWAYS fail-closed `needs_human` with isolated
      per-task `infra_errors` and `infra_retryable` flag (clean Chinese summaries, never leaking
      raw JSON stacks or cross-task stderr).
    - In-batch hot-standby failover runs replace infra-failed primary slots seamlessly in quorum
      calculation (without inflating required reviewer count) while preserving `infra_errors`,
      `failover_events`, and `degraded_same_family` audit metadata.
    - Partial reviewer failure (e.g. one model hits quota/timeout while `>= min_valid_reviewers`
      other reviewer(s) succeeded): when `allow_partial_pass=True`, settles using the valid
      verdict(s) and records a transparent degraded-pass audit note; when `False`, escalates.
    - No `reject` & any reviewer `needs_human` -> `needs_human` (merges structured multi-question cards).
    - All valid reviewers `pass` -> `pass`.
    Out-of-scope proposals are collected as structured findings (server settlement decides P0/P1 auto-enqueue).
    """
    per_task_reviews: dict[str, list[tuple[str, dict[str, Any]]]] = {tid: [] for tid in task_ids}
    per_task_errors: dict[str, list[dict[str, Any]]] = {tid: [] for tid in task_ids}
    per_task_failovers: dict[str, list[dict[str, Any]]] = {tid: [] for tid in task_ids}
    per_task_routed_same_family: dict[str, list[str]] = {tid: [] for tid in task_ids}
    all_failover_events: list[dict[str, Any]] = []
    global_failed_runs: list[dict[str, Any]] = []
    proposals: list[dict[str, Any]] = []
    reviewer_errors: list[dict[str, Any]] = []
    reviewer_meta: list[dict[str, Any]] = []

    meta_by_id = {tid: extract_task_rereview_meta((task_review_meta or {}).get(tid) or {}) for tid in task_ids}
    for run in reviewer_runs:
        prof = run.get("profile") or {}
        prof_id = str(prof.get("id") or "").strip()
        tag = f"{prof.get('id', 'reviewer')} ({prof.get('model', '?')}:{prof.get('effort', '?')})"

        raw_err = str(run.get("error") or "").strip()
        run_err_info = (
            run.get("error_info")
            if isinstance(run.get("error_info"), dict)
            and "category" in run["error_info"]
            and "summary_zh" in run["error_info"]
            else (classify_reviewer_error(raw_err) if raw_err else None)
        )
        clean_run_err = str(run_err_info["summary_zh"]) if run_err_info else (raw_err or None)

        meta_item: dict[str, Any] = {
            "id": prof.get("id"),
            "cli": prof.get("cli"),
            "model": prof.get("model"),
            "effort": prof.get("effort"),
            "ok": bool(run.get("ok")),
            "elapsed_s": run.get("elapsed_s"),
            "prompt_sha256": run.get("prompt_sha256"),
            "error": clean_run_err if not run.get("ok") else None,
            "error_category": run_err_info["category"] if (not run.get("ok") and run_err_info) else None,
        }
        if run.get("failover_for"):
            meta_item["failover_for"] = str(run["failover_for"])
        if run.get("degraded_same_family"):
            meta_item["degraded_same_family"] = True
        reviewer_meta.append(meta_item)

        if run.get("ok") and isinstance(run.get("payload"), dict):
            raw_routed_same = run.get("routed_same_family_tasks")
            if isinstance(raw_routed_same, list):
                for rtid in raw_routed_same:
                    rtid_s = str(rtid).strip()
                    if rtid_s in per_task_routed_same_family and (prof_id or tag) not in per_task_routed_same_family[rtid_s]:
                        per_task_routed_same_family[rtid_s].append(prof_id or tag)
            elif run.get("routed_same_family"):
                for item in (run["payload"].get("results") or []):
                    if isinstance(item, dict):
                        rtid_s = str(item.get("task_id") or "").strip()
                        if rtid_s in per_task_routed_same_family and (prof_id or tag) not in per_task_routed_same_family[rtid_s]:
                            per_task_routed_same_family[rtid_s].append(prof_id or tag)

        # Collect structured in-batch failover audit events
        task_fo_map = run.get("task_failover_map") if isinstance(run.get("task_failover_map"), dict) else None
        if task_fo_map is not None:
            for ftid, fev in task_fo_map.items():
                if not isinstance(fev, dict):
                    continue
                ev_copy = dict(fev)
                ev_copy.setdefault("task_id", ftid)
                ev_copy.setdefault("replacement_profile", prof_id or None)
                all_failover_events.append(ev_copy)
                if ftid in per_task_failovers:
                    per_task_failovers[ftid].append(ev_copy)
        else:
            raw_events = run.get("failover_events") if isinstance(run.get("failover_events"), list) else []
            if not raw_events and run.get("failover_for"):
                raw_events = [
                    {
                        "task_id": None,
                        "failed_profile": str(run.get("failover_replaced") or run["failover_for"]),
                        "origin_profile": str(run["failover_for"]),
                        "replacement_profile": prof_id or None,
                        "replacement_family": prof.get("family"),
                        "degraded_same_family": bool(run.get("degraded_same_family", False)),
                        "succeeded": bool(run.get("ok") and isinstance(run.get("payload"), dict)),
                    }
                ]
            for fev in raw_events:
                if not isinstance(fev, dict):
                    continue
                ev_copy = dict(fev)
                ev_copy.setdefault("replacement_profile", prof_id or None)
                all_failover_events.append(ev_copy)
                ev_tid = ev_copy.get("task_id")
                if ev_tid:
                    if str(ev_tid) in per_task_failovers:
                        per_task_failovers[str(ev_tid)].append(ev_copy)
                else:
                    for ftid in task_ids:
                        exp_for_t = (
                            expected_reviewers_by_task.get(ftid)
                            if isinstance(expected_reviewers_by_task, dict)
                            else None
                        )
                        if not exp_for_t:
                            per_task_failovers[ftid].append(ev_copy)
                        else:
                            exp_set = {str(x).strip() for x in exp_for_t}
                            if any(
                                str(ev_copy.get(k) or "").strip() in exp_set
                                for k in ("origin_profile", "failed_profile", "replacement_profile")
                            ):
                                per_task_failovers[ftid].append(ev_copy)

        # Capture isolated per-task failures even when other tasks in the same reviewer run succeeded!
        task_err_map = run.get("task_error_map") if isinstance(run.get("task_error_map"), dict) else None
        if task_err_map is not None:
            for err_tid, err_val in task_err_map.items():
                if err_tid not in per_task_errors:
                    continue
                is_fo_err = bool(task_fo_map and err_tid in task_fo_map)
                if isinstance(err_val, dict) and "category" in err_val and "summary_zh" in err_val:
                    info = {
                        "category": str(err_val["category"]),
                        "retryable": bool(err_val.get("retryable", False)),
                        "summary_zh": str(err_val["summary_zh"]),
                    }
                    is_fo_err = is_fo_err or bool(err_val.get("is_failover", False))
                else:
                    info = classify_reviewer_error(str(err_val or ""))
                err_item: dict[str, Any] = {
                    "reviewer": tag,
                    "reviewer_id": prof_id or None,
                    "category": info["category"],
                    "retryable": info["retryable"],
                    "summary_zh": info["summary_zh"],
                }
                if is_fo_err:
                    err_item["is_failover"] = True
                per_task_errors[err_tid].append(err_item)

        if not run.get("ok") or not isinstance(run.get("payload"), dict):
            info = run_err_info or classify_reviewer_error(raw_err or "reviewer failed")
            err_record: dict[str, Any] = {
                "reviewer": tag,
                "reviewer_id": prof_id or None,
                "category": str(info.get("category") or "cli_error"),
                "retryable": bool(info.get("retryable", False)),
                "summary_zh": str(info.get("summary_zh") or "裁判 CLI 执行异常（非代码缺陷）"),
                "error": str(info.get("summary_zh") or "reviewer failed"),
            }
            if run.get("failover_for"):
                err_record["failover_for"] = str(run["failover_for"])
                err_record["is_failover"] = True
            reviewer_errors.append(err_record)
            if task_err_map is None:
                global_failed_runs.append(err_record)
            continue

        payload = run["payload"]
        for item in payload.get("results") or []:
            if not isinstance(item, dict):
                continue
            tid = str(item.get("task_id") or "").strip()
            if tid in per_task_reviews:
                per_task_reviews[tid].append((tag, item))
        for prop in payload.get("out_of_scope_proposals") or []:
            if isinstance(prop, dict) and str(prop.get("title") or "").strip():
                source_ids = [prop["source_task_id"]] if prop.get("source_task_id") else [
                    item.get("task_id") for item in payload.get("results") or [] if isinstance(item, dict)
                ]
                locked_proposal = any(tid in meta_by_id and is_scope_locked(meta_by_id[tid]) for tid in source_ids)
                proposals.append(
                    {
                        "source": tag,
                        **({"source_task_id": prop["source_task_id"]} if isinstance(prop.get("source_task_id"), str) else {}),
                        "severity": "P2" if locked_proposal else str(prop.get("severity") or "P1"),
                        "title": str(prop.get("title")).strip(),
                        "detail": str(prop.get("detail") or "").strip(),
                        "files": [path for f in prop.get("files") or [] if (path := _normalize_rel_path(f))],
                    }
                )

    merged_results: dict[str, dict[str, Any]] = {}
    ok_reviewer_count = sum(1 for r in reviewer_runs if r.get("ok") and isinstance(r.get("payload"), dict))

    for tid in task_ids:
        entries = per_task_reviews[tid]
        findings: list[dict[str, Any]] = []
        questions: list[dict[str, Any]] = []
        summaries: list[str] = []
        verdicts: list[str] = []
        tmeta = meta_by_id[tid]
        scope_lock_active = is_scope_locked(tmeta)
        locked_ids = {f["finding_id"] for f in tmeta["locked_rework_findings"]}
        downgraded_findings: list[dict[str, Any]] = []
        checks: dict[str, dict[str, Any]] = {}
        blocking_ids: set[str] = set()

        for tag, item in entries:
            v = str(item.get("verdict") or "needs_human").strip().lower()
            if item.get("summary"):
                summaries.append(f"[{tag}] {str(item['summary']).strip()}")
            for check in item.get("locked_finding_statuses") or []:
                if not isinstance(check, dict):
                    continue
                fid = check.get("finding_id")
                status = check.get("status")
                if status in _CHECK_STATUSES and not str(check.get("evidence") or "").strip():
                    check = {**check, "status": "insufficient_evidence"}
                    status = check["status"]
                if fid in locked_ids and status in _CHECK_STATUSES:
                    previous = checks.get(fid)
                    if not previous or _CHECK_STATUSES.index(status) > _CHECK_STATUSES.index(previous["status"]):
                        checks[fid] = {**check, "source": tag}

            has_blocking = False
            minor_only = bool(item.get("findings"))
            demoted = 0
            use_single_downgrade = bool(scope_lock_single_reviewer_downgrade) and scope_lock_active and len(entries) == 1
            for f in item.get("findings") or []:
                if not isinstance(f, dict) or not str(f.get("detail") or "").strip():
                    minor_only = False
                    continue
                # Reviewers reference frozen IDs. The server assigns new identities from content.
                fid = _matches_locked_finding(f, tmeta["locked_rework_findings"]) or finding_fingerprint(f)
                norm_f = {
                    **f,
                    "finding_id": fid,
                    "source": tag,
                    "severity": str(f.get("severity") or "").strip().lower(),
                    "confidence": _finding_confidence(f),
                    "location": str(f.get("location") or "").strip(),
                    "evidence_quote": str(f.get("evidence_quote") or f.get("evidence") or "").strip()[:300],
                    "detail": str(f["detail"]).strip(),
                }
                if _profile_nonblocking(norm_f, tmeta):
                    if norm_f["severity"] in ("major", "blocker"):
                        proposal = scope_lock_proposal(tid, norm_f)
                        proposals.append({**proposal, "downgraded_by": "review_profile"})
                    else:
                        findings.append(norm_f)
                    continue
                if norm_f["severity"] == "minor" and (
                    tmeta["review_profile"] == "artifact_integrity" or "regression_cause" in f
                ):
                    findings.append(norm_f)
                    continue
                minor_only = False
                # Match on the supplied identity before assigning IDs to new reports.
                eligible = blocking_finding_reason(
                    f,
                    tmeta,
                    min_reject_confidence,
                    item.get("locked_finding_statuses"),
                    single_reviewer_downgrade=use_single_downgrade,
                )
                if eligible and v == "reject":
                    has_blocking = True
                    blocking_ids.add(norm_f["finding_id"])
                elif scope_lock_active and not (eligible and v == "needs_human"):
                    demoted += 1
                    downgraded_findings.append(norm_f)
                    proposals.append(scope_lock_proposal(tid, norm_f))
                    continue
                findings.append(norm_f)
            if demoted:
                summaries.append(f"[DCP 合并器] 高轮次范围锁定降级：[{tag}] 的 {demoted} 项建议已列入 P2 报告")
            if v == "reject" and not has_blocking:
                v = "pass" if demoted or minor_only else "needs_human"
                if v == "needs_human":
                    summaries.append(f"[DCP 合并器] [{tag}] 给出 reject 但缺少高置信度 blocker/major 证据")
            verdicts.append(v)
            for idx, q in enumerate(item.get("questions") or [], 1):
                if isinstance(q, dict) and str(q.get("question") or "").strip():
                    q_copy = dict(q)
                    q_copy["id"] = f"{prof_short(tag)}_{q.get('id') or f'q{idx}'}"
                    q_copy["source"] = tag
                    questions.append(q_copy)

        # Settlement with configurable single-side fault tolerance (never passes with 0 valid verdicts)
        expected_ids = (
            expected_reviewers_by_task.get(tid)
            if isinstance(expected_reviewers_by_task, dict) and expected_reviewers_by_task.get(tid)
            else None
        )
        expected_id_set = {str(x).strip() for x in expected_ids} if expected_ids is not None else None
        task_failovers = list(per_task_failovers[tid])
        routed_same_profs = list(per_task_routed_same_family[tid])
        failover_same_family = any(
            bool(ev.get("degraded_same_family")) and bool(ev.get("succeeded")) for ev in task_failovers
        )
        degraded_same_family = failover_same_family or bool(routed_same_profs)
        if expected_ids is not None:
            total_reviewers = len(expected_ids)
        else:
            primary_run_count = sum(1 for r in reviewer_runs if not _is_failover_only_run_for_task(r, tid))
            total_reviewers = primary_run_count if primary_run_count > 0 else len(reviewer_runs)
        valid_count = len(entries)
        is_partial = valid_count < total_reviewers
        degraded_pass = False

        # Build isolated infra error list strictly scoped to this task
        task_infra_errors: list[dict[str, Any]] = list(per_task_errors[tid])
        seen_err_keys = {(e["reviewer"], e["category"]) for e in task_infra_errors}
        failover_related_ids = {
            str(ev.get(k) or "").strip()
            for ev in task_failovers
            for k in ("origin_profile", "failed_profile", "replacement_profile")
            if ev.get(k)
        }
        for ge in global_failed_runs:
            if expected_id_set is not None:
                ge_rid = str(ge.get("reviewer_id") or "").strip()
                ge_ffor = str(ge.get("failover_for") or "").strip()
                if (
                    ge_rid not in expected_id_set
                    and ge_ffor not in expected_id_set
                    and ge_rid not in failover_related_ids
                ):
                    continue
            ek = (ge["reviewer"], ge["category"])
            if ek not in seen_err_keys:
                seen_err_keys.add(ek)
                err_item: dict[str, Any] = {
                    "reviewer": ge["reviewer"],
                    "reviewer_id": ge.get("reviewer_id"),
                    "category": ge["category"],
                    "retryable": ge["retryable"],
                    "summary_zh": ge["summary_zh"],
                }
                if ge.get("is_failover"):
                    err_item["is_failover"] = True
                task_infra_errors.append(err_item)

        succeeded_failovers = [ev for ev in task_failovers if ev.get("succeeded")]
        if succeeded_failovers:
            fo_parts: list[str] = []
            for ev in succeeded_failovers:
                src_p = str(ev.get("failed_profile") or ev.get("origin_profile") or "?")
                dst_p = str(ev.get("replacement_profile") or "?")
                if ev.get("degraded_same_family"):
                    fo_parts.append(f"{src_p} -> {dst_p}（同族降级 degraded_same_family）")
                else:
                    fo_parts.append(f"{src_p} -> {dst_p}")
            summaries.append(f"[DCP 合并器] 同批次热备补位成功：{'；'.join(fo_parts)}")
        if routed_same_profs and not failover_same_family:
            summaries.append(
                f"[DCP 合并器] 异质裁判模型配额不足或不可用，已自动降级使用同质模型完成复审（degraded_same_family）：{', '.join(routed_same_profs)}"
            )

        infra_retryable = False
        if "reject" in verdicts:
            final_verdict = "reject"
        elif valid_count == 0 or ok_reviewer_count == 0:
            final_verdict = "needs_human"
            infra_retryable = _compute_infra_retryable(task_infra_errors)
            if task_infra_errors:
                err_txt = "；".join(f"{e['reviewer']}：{e['summary_zh']}" for e in task_infra_errors)
                if infra_retryable:
                    summaries.append(
                        f"[DCP 合并器] 裁判基础设施临时故障（0/{total_reviewers} 路有效，非代码缺陷，建议切换备用裁判或稍后重试）：{err_txt}"
                    )
                else:
                    summaries.append(
                        f"[DCP 合并器] 全部裁判执行失败（0/{total_reviewers} 路有效，等待备用裁判重审）：{err_txt}"
                    )
            else:
                summaries.append(f"[DCP 合并器] 未收到任何有效裁决（0/{total_reviewers}），fail-closed 转人工确认")
        elif "needs_human" in verdicts:
            final_verdict = "needs_human"
        elif is_partial and (not allow_partial_pass or valid_count < max(1, min_valid_reviewers)):
            final_verdict = "needs_human"
            infra_retryable = _compute_infra_retryable(task_infra_errors)
            if task_infra_errors:
                err_txt = "；".join(f"{e['reviewer']}：{e['summary_zh']}" for e in task_infra_errors)
                if infra_retryable:
                    summaries.append(f"[DCP 合并器] 部分裁判基础设施临时故障，严格模式等待重试：{err_txt}")
                else:
                    summaries.append(f"[DCP 合并器] 部分裁判执行失败，严格模式转人工确认：{err_txt}")
            else:
                summaries.append(f"[DCP 合并器] 仅收到 {valid_count}/{total_reviewers} 路裁决，严格模式转人工确认")
        elif verdicts and all(v == "pass" for v in verdicts):
            final_verdict = "pass"
            if is_partial:
                degraded_pass = True
                err_hint = (
                    f"（异常路：{'；'.join(f'{e['reviewer']}：{e['summary_zh']}' for e in task_infra_errors)}）"
                    if task_infra_errors
                    else ""
                )
                summaries.append(
                    f"[DCP 合并器] 容错降级放行：已收到 {valid_count}/{total_reviewers} 路有效 PASS，按有效裁判结果自动通过{err_hint}"
                )
        else:
            final_verdict = "needs_human"

        if final_verdict == "pass" and locked_ids and (
            tmeta["locked_rework_version"] or any("locked_finding_statuses" in item for _, item in entries)
        ):
            unverified = sorted(fid for fid in locked_ids if checks.get(fid, {}).get("status") != "closed")
            if unverified:
                final_verdict = "needs_human"
                infra_retryable = True
                summaries.append(f"[DCP 合并器] 裁判尚未核销冻结项，等待重新核查：{', '.join(unverified)}")

        blocker_count = sum(1 for f in findings if f.get("severity") == "blocker")
        major_count = sum(1 for f in findings if f.get("severity") == "major")
        merged_results[tid] = {
            "task_id": tid,
            "verdict": final_verdict,
            "degraded_pass": degraded_pass,
            "degraded_same_family": degraded_same_family,
            "failover_events": task_failovers,
            "infra_retryable": infra_retryable,
            "infra_errors": task_infra_errors,
            "summaries": summaries,
            "findings": findings,
            "blocker_count": blocker_count,
            "major_count": major_count,
            "blocking_finding_ids": sorted(blocking_ids),
            "locked_finding_statuses": list(checks.values()),
            "scope_lock_active": scope_lock_active,
            "scope_lock_downgraded_findings": downgraded_findings,
            "questions": questions,
            "reviewer_verdicts": {tag: str(item.get("verdict")) for tag, item in entries},
        }

    return {
        "reviewers": reviewer_meta,
        "reviewer_errors": reviewer_errors,
        "failover_events": all_failover_events,
        "results": merged_results,
        "out_of_scope_proposals": proposals,
        "merged_at": time.time(),
    }


def reviewer_policy_with_cooldowns(policy, cooldown_profiles):
    disabled = set(policy["disabled_reviewers"])
    cooling = set(cooldown_profiles) - disabled
    return {**policy, "cooldown_profiles": sorted(cooling), "disabled_reviewers": sorted(disabled | cooling)}


def select_fixed_reviewers(policy, available, *, author_families=()):
    defaults = policy["default_reviewers"]
    reviewers = [available[key] for key in defaults if key not in policy["disabled_reviewers"]]
    missing = len(set(defaults).intersection(policy["cooldown_profiles"]))
    if missing and policy["enable_failover"]:
        pool = {key: available[key] for key in policy["fallback_reviewers"]}
        standby = select_failover_candidates(
            [], [p.profile_id for p in reviewers], available_profiles={**pool, **available},
            disabled_profiles=policy["disabled_reviewers"], author_families=author_families,
            allow_same_family_failover=policy["allow_same_family_failover"], max_candidates=missing,
        )
        reviewers.extend(item["profile"] for item in standby)
        missing -= len(standby)
    if missing and (not policy["allow_partial_pass"] or len(reviewers) < policy["min_valid_reviewers"]):
        return []
    return reviewers


def configured_reviewers(packet, policy, available, *, pre_land=True):
    registry = next((prof.registry for prof in available.values() if prof.registry), None)
    family, _ = infer_task_author_family(packet, default_author_family=policy["default_author_family"], registry=registry, profiles=available)
    if policy["auto_route_by_author"]:
        if pre_land and policy["min_valid_reviewers"] > 1:
            policy = {**policy, "lightweight_single_reviewer": False}
        reviewers = select_reviewers_for_task(
            packet, family, available, policy=policy, disabled_profiles=policy["disabled_reviewers"],
            cooldown_profiles=policy["cooldown_profiles"], strict_cooldown_skip=pre_land,
        )
    elif pre_land:
        reviewers = select_fixed_reviewers(policy, available, author_families=[family])
    else:
        reviewers = select_fixed_post_land_reviewers(policy, available, policy["cooldown_profiles"])
    return family, reviewers


def _first_pass_plan(config, packet, reviewers, policy):
    meta = extract_task_rereview_meta(packet)
    return FirstPassPlan.for_candidate(review_pre_land_cfg(config), packet, _review_round(meta) == "R1",
                                       reviewers, policy["max_workers"])


def _merge_candidate_runs(packet, policy, reviewers, runs, first_pass=None):
    tid = packet["task_id"]
    expected = resolve_effective_expected_reviewers({tid: [p.profile_id for p in reviewers]}, runs)
    merged = merge_batch_verdicts(
        runs, task_ids=[tid], expected_reviewers_by_task=expected, task_review_meta={tid: packet},
        scope_lock_single_reviewer_downgrade=policy["scope_lock_single_reviewer_downgrade"],
        min_reject_confidence=policy["min_reject_confidence"], allow_partial_pass=policy["allow_partial_pass"],
        min_valid_reviewers=policy["min_valid_reviewers"],
    )
    result = merged["results"][tid]
    if first_pass:
        merge_first_pass_findings(result)
        result["first_pass"] = first_pass.summarize(runs)
    locked = {f["finding_id"] for f in extract_task_rereview_meta(packet)["locked_rework_findings"]}
    if result["verdict"] == "pass" and locked - closed_finding_ids(result["locked_finding_statuses"]):
        result.update(verdict="needs_human", error="candidate has unresolved frozen findings")
    return {**result, "reviewer_runs": runs, "out_of_scope_proposals": merged["out_of_scope_proposals"]}


def _candidate_routing_packet(task_packet):
    # A previous delivery's commit and paths do not describe the current candidate.
    ctx = dict(task_packet.get("context") or {})
    ctx.pop("completion_summary", None)
    ctx.pop("recent_commits", None)
    return {**task_packet, "context": ctx}


def _matches_verdict_schema(value, schema):
    """Check the JSON types, fields and bounds used by BATCH_VERDICT_SCHEMA (stdlib only)."""
    kind = {dict: "object", list: "array", str: "string", int: "number",
            float: "number", bool: "boolean", type(None): "null"}[type(value)]
    allowed = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
    if kind not in allowed:
        return False
    if isinstance(value, dict):
        # Stored reviewer runs before diagnosis omit only this nullable advisory field.
        return (all(key in value or (key == "diagnosis" and schema["properties"][key] is DIAGNOSIS_SCHEMA)
                    for key in schema["required"])
                and all(key in schema["properties"] and _matches_verdict_schema(v, schema["properties"][key])
                        for key, v in value.items()))
    if isinstance(value, list):
        return all(_matches_verdict_schema(item, schema["items"]) for item in value)
    if "minimum" in schema and not schema["minimum"] <= value <= schema["maximum"]:
        return False
    return "enum" not in schema or value in schema["enum"]


def _check_candidate_pass_runs(runs, packet, policy, profiles, family, reviewers):
    tid = packet["task_id"]
    primary = {p.profile_id for p in reviewers}
    meta = extract_task_rereview_meta(packet)
    if not isinstance(runs, list) or not runs or len(runs) > len(profiles):
        raise ValidationError("candidate pass requires reviewer_runs")
    by_id = {}
    successful_slots = set()
    successful_models = set()
    replacements = {}
    for run in runs:
        if not isinstance(run, dict) or not isinstance(run.get("profile"), dict) or type(run.get("ok")) is not bool:
            raise ValidationError("invalid candidate reviewer run")
        profile = run["profile"]
        rid = profile.get("id")
        if not isinstance(rid, str) or rid not in profiles or rid in by_id or rid in policy["disabled_reviewers"]:
            raise ValidationError("unknown, duplicate or disabled candidate reviewer")
        configured = profiles[rid].to_dict()
        if any(profile.get(key) != configured[key] for key in ("model", "cli", "family", "effort")):
            raise ValidationError("candidate reviewer profile mismatch")
        by_id[rid] = run
        # A pass never short-circuits other primary slots. Standbys replace one failed slot each.
        if run.get("short_circuited_profiles"):
            raise ValidationError("short-circuited candidate pass")
        origin = rid
        if rid not in primary:
            events = run.get("task_failover_map")
            event = events.get(tid) if isinstance(events, dict) else None
            if (not policy["enable_failover"] or not isinstance(event, dict)
                    or not isinstance(event.get("origin_profile"), str) or event["origin_profile"] not in primary
                    or not isinstance(event.get("failed_profile"), str) or event.get("replacement_profile") != rid
                    or event.get("replacement_family") != configured["family"]
                    or event.get("degraded_same_family") is not (configured["family"] == family)
                    or event.get("task_id") != tid or event.get("succeeded") is not run["ok"]
                    or run.get("failover_for") != event["origin_profile"]
                    or run.get("failover_events") != [event]):
                raise ValidationError("invalid candidate failover evidence")
            origin = event["origin_profile"]
            replacements[rid] = event
        elif any(run.get(k) for k in ("task_failover_map", "failover_events", "failover_for")):
            raise ValidationError("primary candidate reviewer cannot replace another slot")
        if not run["ok"]:
            if run.get("payload") is not None or not isinstance(run.get("error"), str) or not run["error"].strip():
                raise ValidationError("invalid failed reviewer evidence")
            continue
        payload = run.get("payload")
        if (not _matches_verdict_schema(payload, BATCH_VERDICT_SCHEMA) or len(payload["results"]) != 1
                or payload["results"][0]["task_id"] != tid or run.get("error") or run.get("task_error_map")
                or origin in successful_slots):
            raise ValidationError("expected one successful reviewer result for one candidate slot")
        if (policy["auto_route_by_author"] and profiles[rid].resolved_family() == family
                and not policy["allow_same_family_failover"]):
            raise ValidationError("candidate reviewer is from the author's model family")
        result = payload["results"][0]
        digest = run.get("prompt_sha256")
        if (not result["summary"].strip() or not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{16}", digest)
                or type(run.get("elapsed_s")) not in (int, float) or not 0 <= run["elapsed_s"] < float("inf")):
            raise ValidationError("incomplete candidate reviewer evidence")
        if _incomplete_checklist(result, meta, policy["min_reject_confidence"]):
            raise ValidationError("candidate reviewer did not verify the frozen checklist")
        if result["verdict"] == "pass" and any(
            blocking_finding_reason(f, meta, policy["min_reject_confidence"], result["locked_finding_statuses"])
            for f in result["findings"]
        ):
            raise ValidationError("passing reviewer reported a blocking finding")
        successful_models.add(configured["model"].casefold())
        successful_slots.add(origin)
    # Partial pass tolerates evidenced failures. Dropping a primary could hide its veto.
    if not primary.issubset(by_id):
        raise ValidationError("missing primary candidate reviewer evidence")
    if len(successful_models) < policy["min_valid_reviewers"] or (
        not policy["allow_partial_pass"] and successful_slots != primary
    ):
        raise ValidationError("insufficient candidate reviewer quorum")
    _check_candidate_failovers(replacements, by_id, policy, profiles, family, len(successful_slots))


def _check_candidate_failovers(replacements, by_id, policy, profiles, family, successes):
    if policy["max_failover_attempts"] is not None and len(replacements) > policy["max_failover_attempts"]:
        raise ValidationError("candidate failover budget exceeded")
    for rid, event in replacements.items():
        failed = event["failed_profile"]
        origin = event["origin_profile"]
        failed_run = by_id.get(failed)
        if not failed_run or not (
            is_reviewer_infra_error(failed_run) or _extract_run_error_info(failed_run)["category"] == "cli_error"
        ):
            raise ValidationError("candidate failover lacks an eligible reviewer failure")
        seen = {rid}
        while failed != origin and failed in replacements and failed not in seen:
            seen.add(failed)
            if by_id[failed]["ok"] or replacements[failed]["origin_profile"] != origin:
                break
            failed = replacements[failed]["failed_profile"]
        if failed != origin or origin not in by_id or by_id[origin]["ok"]:
            raise ValidationError("candidate failover lacks a failed primary")
        if profiles[rid].resolved_family() == family and (
            not policy["allow_same_family_failover"]
            or (policy["allow_partial_pass"] and policy["min_valid_reviewers"] == 1 and successes > 1)
            or any(
                p.resolved_family() != family and pid not in by_id and pid not in policy["disabled_reviewers"]
                for pid, p in profiles.items()
            )
        ):
            raise ValidationError("candidate same-family failover lacks cross-family failures")


def validate_candidate_pass(
    review: dict[str, Any], task_packet: dict[str, Any], project_config: dict[str, Any],
    *, cooldown_profiles=(),
) -> dict[str, Any]:
    """Reconstruct a remote pass from the authorized reviewer slots and the original task packet."""
    packet = _candidate_routing_packet(task_packet)
    project_config = candidate_reviewer_config(project_config)
    policy = reviewer_policy_with_cooldowns(acceptance_batch_policy(project_config), cooldown_profiles)
    profiles = resolve_reviewer_profiles(project_config)
    family, reviewers = configured_reviewers(packet, policy, profiles)
    runs = review.get("reviewer_runs")
    _check_candidate_pass_runs(runs, packet, policy, profiles, family, reviewers)
    try:
        merged = _merge_candidate_runs(packet, policy, reviewers, runs,
                                       _first_pass_plan(project_config, packet, reviewers, policy))
    except (TypeError, KeyError, ValueError, AttributeError) as exc:
        raise ValidationError("malformed reviewer run metadata") from exc
    if merged["verdict"] != "pass":
        raise ValidationError("candidate evidence does not establish a pass")
    if any(review[key] != value for key, value in merged.items() if key in review):
        raise ValidationError("candidate report contradicts reviewer evidence")
    return merged


def run_pre_land_candidate_review(
    *, task_packet: dict[str, Any], base_sha: str, head_sha: str,
    candidate_tree_oid: str, workdir: Path, project_config: dict[str, Any] | None = None,
    cancel_event: threading.Event | None = None, on_reviewer_call: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Review the pinned candidate with the same baseline selection as batch acceptance."""
    for name, oid in (("base_sha", base_sha), ("head_sha", head_sha), ("candidate_tree_oid", candidate_tree_oid)):
        check_git_sha(oid, name)
    if not workdir.is_absolute():
        raise ValidationError("candidate workdir must be absolute")
    actual = subprocess.run(
        ["git", "-C", str(workdir), "rev-parse", "HEAD", "HEAD^{tree}"],
        capture_output=True, text=True, timeout=10, check=True,
    ).stdout.splitlines()
    if actual != [head_sha, candidate_tree_oid]:
        raise ValidationError("candidate checkout does not match pinned head and tree")

    cooldown_profiles = review_post_land_cfg(project_config).get("cooldown_profiles") or ()
    project_config = candidate_reviewer_config(project_config)
    policy = reviewer_policy_with_cooldowns(acceptance_batch_policy(project_config), cooldown_profiles)
    mb = subprocess.run(
        ["git", "-C", str(workdir), "merge-base", base_sha, head_sha],
        capture_output=True, text=True, timeout=10, check=False,
    )
    diff_base = mb.stdout.strip() if mb.returncode == 0 and mb.stdout.strip() else base_sha
    routing_packet = _candidate_routing_packet(task_packet)
    available = resolve_reviewer_profiles(project_config)
    family, reviewers = configured_reviewers(routing_packet, policy, available)
    first_pass = _first_pass_plan(project_config, routing_packet, reviewers, policy)
    diff_budget = policy["precompute_diff_max_chars"] or 12000
    packet = {**routing_packet, "author_family": family, "commit_sha": head_sha, "candidate_base_sha": diff_base}
    author_model, _ = infer_task_author_model(routing_packet, profiles=available)
    if author_model:
        packet["author_model"] = author_model
    if mb.returncode and not packet.get("rereview_full_fallback_reason"):
        packet["rereview_full_fallback_reason"] = "incomparable base: candidate has no verified merge base"
    rubric_text = None
    if policy["rubric_file"]:
        rubric_path = (workdir / policy["rubric_file"]).resolve()
        if rubric_path.is_relative_to(workdir.resolve()) and rubric_path.is_file():
            with rubric_path.open(encoding="utf-8", errors="replace") as rubric:
                rubric_text = rubric.read(4000)

    pre_cfg = review_pre_land_cfg(project_config)
    raw_total = pre_cfg.get("timeout_seconds")
    raw_rev_cap = pre_cfg.get("reviewer_timeout_seconds")
    deadline: float | None = None
    deadline_event: DeadlineCancelEvent | None = None
    effective_cancel = cancel_event
    if type(raw_total) in (int, float) and math.isfinite(raw_total) and raw_total > 0:
        deadline = time.monotonic() + float(raw_total)
        deadline_event = DeadlineCancelEvent(cancel_event, deadline)
        effective_cancel = deadline_event
    per_attempt_cap: float | None = (
        float(raw_rev_cap)
        if type(raw_rev_cap) in (int, float) and math.isfinite(raw_rev_cap) and raw_rev_cap > 0
        else None
    )

    quorum = {key: policy[key] for key in ("allow_partial_pass", "min_valid_reviewers", "min_reject_confidence")}
    runs = run_per_task_reviewers_parallel(
        reviewers, on_reviewer_call=on_reviewer_call, project_id=packet["project_id"], task_packets=[packet], workdir=workdir,
        available_profiles=available, disabled_profiles=policy["disabled_reviewers"], cancel_event=effective_cancel,
        enable_failover=policy["enable_failover"], allow_same_family_failover=policy["allow_same_family_failover"],
        max_failover_attempts=policy["max_failover_attempts"], max_workers=policy["max_workers"],
        execution_mode="parallel" if first_pass else policy["execution_mode"], first_pass=first_pass,
        escalating_preferred_order=policy["escalating_preferred_order"],
        rubric_file_content=rubric_text, project_rubric_notes=policy["rubric_notes"],
        author_model_review_prompts=policy["author_model_review_prompts"],
        max_transient_retries=policy["max_transient_retries"], transient_retry_delay_sec=policy["transient_retry_delay_sec"],
        deadline_monotonic=deadline, per_attempt_timeout_cap_sec=per_attempt_cap, precompute_diff_max_chars=diff_budget,
        **quorum,
    )
    review = _merge_candidate_runs(packet, policy, reviewers, runs, first_pass)
    if review["verdict"] == "pass":
        try:
            _check_candidate_pass_runs(runs, routing_packet, policy, available, family, reviewers)
        except ValidationError as exc:
            review = {**review, "verdict": "needs_human", "infra_retryable": False, "error": str(exc)}
    if (
        deadline_event is not None
        and deadline_event.deadline_expired
        and review.get("verdict") not in ("pass", "reject", "uncertain")
    ):
        return {
            "verdict": "error",
            "infra_reason": "timeout",
            "infra_retryable": True,
            "error": "pre-land review deadline expired",
            **({"first_pass": review["first_pass"]} if first_pass else {}),
            "findings": [],
            "reviewer_runs": runs,
        }
    return review


def prof_short(tag: str) -> str:
    return "".join(ch if ch.isalnum() else "_" for ch in tag.split()[0].lower()).strip("_") or "rev"


_UPSTREAM_RULE = ("- Use verified changed files for scope, even outside task.owned_paths. Keep all frozen checks. "
                  "NEVER reject for unrelated upstream code or runtime issues. Record them in out_of_scope_proposals.")

_REVIEW_RUBRICS = {
    "code_strict": (
        "Trace the real production imports and wiring from the live CLI/server/runtime entrypoint through "
        "callers, configuration, auth before side effects, and the actual DB target. Check real runtime state, "
        "swallowed exceptions and failure paths, silent fallbacks, and placeholder inputs ([]/{}/stubs). "
        "Verify that tests exercise the real behavior and its failure boundaries. CI owns lint, static "
        "import-contracts and full test-suite execution. Do not rerun them. Use targeted read-only verification.\n"
        "- blocker (P0): reachable trigger and concrete production impact: unreachable required entrypoint, "
        "missing required capability, crash, safety/auth bypass, data corruption, or a hollow live path.\n"
        "- major (P1): a concrete counterexample on a supported input, boundary, concurrency, error-handling "
        "or contract, or tests that replace the core behavior with mocks or only assert tautologies.\n"
        "- minor: style, optional hardening or non-substantive redundancy; never blocks."
    ),
    "artifact_integrity": (
        "Review the delivered conclusion, its supporting evidence and the declared machine-readable consumer "
        "contract. Recompute decisive metrics and redline verdicts. Use reproducible spot-checks on repetitive "
        "detail rows. Identify the affected AC, metric or consumer and give the sample, formula and location "
        "needed to reproduce the result.\n"
        "- blocker (P0): a recomputable error changes the main decision/redline verdict, a wrong dataset, unit "
        "or scope invalidates core evidence, or missing mandatory primary evidence makes the conclusion unverifiable.\n"
        "- major (P1): a concrete generation, reconciliation or provenance defect substantially corrupts a required "
        "result even if the overall verdict stays negative, or a missing declared mandatory machine-readable field "
        "breaks its downstream consumer.\n"
        "- minor only: wording, ordering, formatting, optional or duplicate columns, unrequested granular expansions "
        "and rounding within declared precision. Their count never escalates severity. Never require archive bloat "
        "or create a P2 follow-up for ordinary minor findings."
    ),
}


def _format_diff_scope(pkt: dict[str, Any], meta: dict[str, Any], head: str) -> list[str]:
    base = pkt.get("candidate_base_sha") or pkt.get("base_sha")
    prior = meta["prior_review_sha"]
    rereview = _review_round(meta) != "R1"
    reason = meta["rereview_full_fallback_reason"]
    delta = rereview and prior and head and not reason
    lines = []
    if delta:
        lines.append(f"- Re-review delta diff: inspect only `git diff {prior}..{head} -- <path>`.")
        patch = str(pkt.get("rereview_delta_diff") or "")
        if patch:
            lines.extend(["```diff", patch[:6000], "```"])
            if len(patch) > 6000:
                lines.append("[TRUNCATED]")
        if not is_scope_locked(meta) and pkt.get("rereview_path_diff"):
            lines.extend(["- File excerpt from the same delta:", "```diff", pkt["rereview_path_diff"], "```"])
    else:
        if rereview:
            lines.append(f"- Full audit fallback: {reason or 'missing prior review SHA or reviewed head'}.")
        if base and head:
            lines.append(f"- Full diff scope: inspect `git diff {base}..{head} -- <path>`.")
        elif head:
            lines.append(f"- Full landed commit scope: inspect `git show --first-parent {head} -- <path>`.")
        else:
            lines.append("- Full task scope: inspect the delivered changes for the listed requirements.")
        if pkt.get("bounded_diff"):
            lines.extend(["- Bounded commit diff:", "```diff", pkt["bounded_diff"], "```"])
    if pkt.get("diff_stat") and not (delta and pkt.get("bounded_diff")):
        lines.extend(["- Commit diff stat (selected scope):", "```",
                      "\n".join(str(pkt["diff_stat"]).strip().splitlines()[:35]), "```"])
    return lines


def _format_task_context_markdown(
    pkt: dict[str, Any],
    *,
    compact: bool = False,
    min_reject_confidence: float = 0.75,
    author_model_review_prompts: dict[str, str] | None = None,
) -> str:
    tid = str(pkt.get("task_id") or "")
    title = str(pkt.get("title") or "")
    ac_list = list(pkt.get("acceptance") or [])
    owned = list(pkt.get("owned_paths") or [])
    depends = list(pkt.get("depends_on") or [])
    ctx = pkt.get("context") if isinstance(pkt.get("context"), dict) else {}
    exp_ac_list = list(pkt.get("exploratory_acceptance", ctx.get("exploratory_acceptance")) or [])
    commits = [c for c in (ctx.get("recent_commits") or []) if isinstance(c, dict)]
    head_sha = _landed_commit_sha(pkt)
    al = ctx.get("goal_alignment") if isinstance(ctx.get("goal_alignment"), dict) else {}
    goal_items = [it for it in (al.get("unaccepted_items") or []) if isinstance(it, dict)]
    decisions = [d for d in (pkt.get("human_decisions") or ctx.get("human_decisions") or []) if isinstance(d, dict)]
    notes = [n for n in (pkt.get("human_notes") or ctx.get("human_notes") or []) if isinstance(n, dict)]
    description = pkt.get("description") or ""
    issue_body = pkt.get("issue_body", ctx.get("issue_body")) or ""
    author_fam = str(pkt.get("author_family") or "").strip()
    inferred_model, _ = infer_task_author_model(pkt)
    author_model = str(pkt.get("author_model") or inferred_model or "").strip().lower()
    prompt_map = DEFAULT_AUTHOR_MODEL_REVIEW_PROMPTS if author_model_review_prompts is None else author_model_review_prompts
    matched_model_key, model_custom_prompt = resolve_author_model_review_prompt(author_model, prompt_map)

    author_tags: list[str] = []
    if author_fam:
        author_tags.append(f"author_family: `{author_fam}`")
    if author_model:
        author_tags.append(f"author_model: `{author_model}`")
    author_suffix = f" ({', '.join(author_tags)})" if author_tags else ""
    rereview_meta = extract_task_rereview_meta(pkt)
    profile = rereview_meta["review_profile"]
    review_round = _review_round(rereview_meta)
    reject_count = rereview_meta["review_reject_count"]
    locked_findings = rereview_meta["locked_rework_findings"]
    prev_findings = rereview_meta["previous_findings"]
    lines = [f"### Task `{tid}`: {title}"]
    if not compact:
        lines.append(f"- Review profile: `{profile}`. Review round: `{review_round}`.")
    lines.append(f"- Reviewed commit: `{head_sha or 'unknown'}`{author_suffix}")
    scoped = _scoped_spec(rereview_meta)
    if not compact:
        if scoped:
            base = pkt.get("candidate_base_sha") or pkt.get("base_sha")
            if base and head_sha:
                lines.append(f"- Candidate range: `{base}..{head_sha}`.")
        else:
            lines.extend(_format_diff_scope(pkt, rereview_meta, head_sha))
    if depends:
        lines.append(f"- Depends on: {', '.join(f'`{d}`' for d in depends)}")
    downstream = pkt.get("downstream_tasks") or ctx.get("downstream_tasks") or []
    if isinstance(downstream, list):
        entries = [f"  - `{task['task_id']}` ({task['state']}) {task['title']}" for task in downstream[:5]
                   if isinstance(task, dict) and all(task.get(key) for key in ("task_id", "state", "title"))]
        if entries:
            lines.extend(["- Downstream / follow-up tasks:", *entries])
    if "changed_files_verified" in pkt:
        files = finding_scope(pkt)
        scope = ", ".join(f"`{path}`" for path in files[:64])
        lines.append(f"- Verified changed files ({len(files)}, first 64 shown): {scope}" if files else
                     "- Changed files unverified. Inspect the full diff before excluding any finding.")
    elif owned:
        lines.append(f"- Owned paths: {', '.join(f'`{p}`' for p in owned)}")
    if goal_items:
        lines.append("- Bound unaccepted capability items:")
        for gi in goal_items:
            lines.append(f"  - `{gi.get('code') or gi.get('id')}` ({gi.get('remaining_weight', 0)} pts): {gi.get('outcome', '')}")
    if ac_list:
        ac_cap = 6 if compact else len(ac_list)
        lines.append("- Acceptance criteria:")
        for ac in ac_list[:ac_cap]:
            lines.append(f"  - {ac}")
        if len(ac_list) > ac_cap:
            lines.append(
                f"  - [TRUNCATED: {len(ac_list) - ac_cap} additional criteria omitted; verify full task before returning pass]"
            )
    if exp_ac_list:
        exp_cap = 6 if compact else len(exp_ac_list)
        lines.append(
            "- Exploratory / Discovery criteria (conclusion-required, NON-BLOCKING on negative finding):"
        )
        for eac in exp_ac_list[:exp_cap]:
            lines.append(f"  - {eac}")
        if len(exp_ac_list) > exp_cap:
            lines.append(
                f"  - [TRUNCATED: {len(exp_ac_list) - exp_cap} additional exploratory criteria omitted]"
            )
        if not compact and not scoped:
            lines.append(
                "  - **Exploratory Review Rule**: Check whether the author evaluated each exploratory item and "
                "recorded an evidence-backed conclusion (or a concrete negative/no-action/deferred rationale). "
                "NEVER `reject` the main task merely because an exploratory item yielded a negative result, "
                "remained deferred, or did not ship extra production code; emit a P2 `out_of_scope_proposals` "
                "entry instead if substantial follow-up engineering is warranted."
            )
    if not compact:
        has_healthy_desc = bool(description) and pkt.get("description_status") != "missing_cas"
        if pkt.get("description_status") == "missing_cas":
            lines.append("- WARNING: Task specification (`description`) CAS snapshot is missing/unavailable; do NOT assume unverified requirements.")
        elif description:
            lines.append("- Task specification (description):")
            lines.append(description)
        if not has_healthy_desc:
            if pkt.get("issue_body_status") == "missing_cas":
                lines.append("- WARNING: Cached GitHub Issue specification (`issue_body`) CAS snapshot is missing/unavailable.")
            elif issue_body:
                lines.append("- Cached GitHub Issue specification:")
                lines.append(issue_body)
    if commits:
        lines.append("- Recent landed commits:")
        for c in commits[: (2 if compact else 5)]:
            lines.append(f"  - `{str(c.get('commit_sha', ''))[:10]}` {c.get('subject', '')}")
    if notes:
        lines.append("- Operator notes:")
        for n in notes[-3:]:
            lines.append(f"  - {str(n.get('note') or '')[:260]}")
    if decisions:
        lines.append("- Binding operator decisions (respect these; do NOT re-litigate settled choices):")
        for d in decisions[-3:]:
            lines.append(f"  - {json.dumps(d, ensure_ascii=False)[:320]}")
    if compact:
        return "\n".join(lines)
    if review_round != "R1":
        strict_lock = is_scope_locked(rereview_meta)
        round_label = (
            f"第 {reject_count} 次复审（已累计打回 {reject_count} 次）"
            if reject_count >= 1
            else "锁定清单复审（已启用 locked_rework_findings）"
        )
        lines.append(f"- **Re-review Scope Lock Protocol** ({round_label}):")
        if locked_findings:
            lines.append("  - **LOCKED CHECKLIST** (`locked_rework_findings` — primary items to verify closed):")
            for lf in locked_findings:
                loc_part = f"`{lf['location']}`: " if lf["location"] else ""
                lines.append(f"    - `{lf['finding_id']}` ({lf['severity']}) {loc_part}{lf['detail'][:300]}")
            locked_ids = {lf["finding_id"] for lf in locked_findings}
            rebuttal_lines = []
            for rebuttal in pkt.get("rework_rebuttals") or ctx.get("rework_rebuttals") or []:
                if (isinstance(rebuttal, dict) and rebuttal.get("finding_id") in locked_ids
                        and head_sha and rebuttal.get("commit_sha") == head_sha and rebuttal.get("evidence")):
                    rebuttal_lines.append(f"  - Author rebuttal for `{rebuttal['finding_id']}` at `{head_sha}`: "
                                          f"{rebuttal['evidence']}")
            if rebuttal_lines:
                rebuttals = "\n".join(rebuttal_lines)
                lines.append(rebuttals if len(rebuttals) <= 2000 else rebuttals[:1988] + " [TRUNCATED]")
        elif prev_findings:
            lines.append("  - Prior rejection findings (`previous_findings` — primary items to verify closed):")
            for pf in prev_findings[:8]:
                loc_part = f"`{pf['location']}`: " if pf["location"] else ""
                lines.append(f"    - ({pf['severity']}) {loc_part}{pf['detail'][:300]}")
            if len(prev_findings) > 8:
                lines.append(f"    - [TRUNCATED: {len(prev_findings) - 8} additional prior findings omitted]")
        lines.append("  - **Binding Re-review Rules**: Verify bound rebuttals first. For each frozen ID give one "
                     "locked_finding_statuses entry: closed / reproducible / insufficient_evidence with observed "
                     "evidence. NO GOALPOST MOVING: never reopen a closed scenario or reuse an ID on another "
                     "function, layer, file or scope. Use previous_finding for the same defect.")
        if scoped:
            lines.append("  - Apply frozen checks only within the declared focus checks.")
        elif strict_lock:
            label = "STRICT SCOPE LOCK (DEEP LOCKED CHECKLIST)" if review_round == "R3+" else "STRICT SCOPE LOCK"
            lines.append(f"  - **{label}**: Eligible findings: {_LOCKED_RULE}; {_REGRESSION_RULE}.")
            lines.append("    Record substantive out-of-scope defects as P2 proposals.")
            if review_round == "R3+":
                exception = "a safety or data integrity blocker (scope data_integrity)"
                if profile == "artifact_integrity":
                    exception += " or a blocker invalidating the core conclusion (scope core_ac)"
                lines.append(f"    Exception: {exception}. Quote decisive evidence. Never reopen settled work.")
        else:
            lines.append("  - **Anti-Scope-Creep Boundary**: Verify prior defects and actual regressions. "
                         "Avoid speculative audits of unrelated work.")
        lines.append('  - Finding scope: "core_ac" | "previous_finding" | "direct_regression" | "edge_case" | "data_integrity".')
    if scoped:
        lines.extend([
            f"- Scoped Checklist: {scoped['summary']}",
            "- Audit ONLY these focus checks. Never perform a line-by-line code audit.",
            *(f"  - {check}" for check in scoped["focus_checks"]),
        ])
        if scoped.get("explicitly_out_of_scope"):
            lines.append("- Explicitly out of scope. Never reject for these:")
            lines.extend(f"  - {check}" for check in scoped["explicitly_out_of_scope"])
        lines.append("- Blocker criteria: " + scoped.get("blocker_criteria", "An in-scope check decisively fails."))
        severities = "blocker or major" if scoped.get("allow_reject_on_major") else "blocker only (major is non-blocking)"
        lines.append(f"- Eligible severity: {severities}. Require confidence >= {min_reject_confidence:.2f}, "
                     "location, verbatim evidence_quote and detail. Pass when the checklist has no eligible veto.")
        if scoped.get("non_blocking_outside_owned_paths", True):
            lines.append(_UPSTREAM_RULE)
        return "\n".join(lines)
    lines.append("<severity_and_verdict_rubric>")
    if review_round != "R1" and not rereview_meta["rereview_full_fallback_reason"] and rereview_meta["prior_review_sha"]:
        if profile == "artifact_integrity":
            lines.append("Re-verify only the frozen findings and metrics directly affected by the revision "
                         "within the selected diff scope, subject to the stated blocker exception.")
        else:
            lines.append("Apply these checks only to the checklist and revision. A changed entrypoint can "
                         "make a production P0/P1 newly reachable in otherwise unchanged code.")
    lines.append(_REVIEW_RUBRICS.get(profile, _REVIEW_RUBRICS["code_strict"]))
    if profile == "artifact_integrity":
        lines.append(_UPSTREAM_RULE)
    if profile == "code_strict" and model_custom_prompt:
        indented_focus = "\n".join(f"  {ln}" if ln.strip() else "" for ln in model_custom_prompt.splitlines())
        lines.append(f"- **Author-model review focus (`{matched_model_key}`)**:\n{indented_focus}")
    lines.append("</severity_and_verdict_rubric>")
    lines.append("- Stop after verifying the in-scope requirements and checklist. Return the task JSON result: "
                 "pass when all in-scope AC and bound capability items are verified and no eligible defect remains, "
                 "reject for a grounded in-scope blocker/major with clear fix "
                 f"direction and explicit confidence >= {min_reject_confidence:.2f}, or needs_human for unresolved "
                 "evidence or a binding decision. Include 1–3 questions with 2–3 options and one recommended "
                 "choice for decisions. A clean pass can have an empty findings array.")
    return "\n".join(lines)


def build_batch_acceptance_prompt(
    project_id: str,
    task_packets: list[dict[str, Any]],
    *,
    batch_context_packets: list[dict[str, Any]] | None = None,
    project_rubric_notes: list[str] | None = None,
    rubric_file_content: str | None = None,
    semantic_bucket_prefixes: Sequence[str] | None = None,
    mechanical_checks: Sequence[dict[str, Any]] | None = None,
    author_model_review_prompts: dict[str, str] | None = None,
    min_reject_confidence: float = 0.75,
) -> str:
    """Build a high-signal, community-calibrated read-only acceptance prompt (zero project hardcoding).

    Passes full context for `<tasks_under_review>` AND a `<batch_context>` overview of all sibling
    tasks in the batch so reviewers never miss cross-task wiring or shared-batch fixes.
    """
    blocks = [
        _format_task_context_markdown(pkt, author_model_review_prompts=author_model_review_prompts,
                                      min_reject_confidence=min_reject_confidence)
        for pkt in task_packets
    ]
    tasks_md = "\n\n".join(blocks)

    target_ids = {str(p.get("task_id") or "") for p in task_packets}
    sibling_packets = [
        p for p in (batch_context_packets or []) if str(p.get("task_id") or "") not in target_ids
    ]
    batch_context_xml = ""
    if sibling_packets:
        target_clusters = {
            _cohort_path_cluster(path) for p in task_packets for path in resolve_effective_task_paths(p)
        }
        target_dependencies = {dep for p in task_packets for dep in p.get("depends_on") or []}
        siblings: list[str] = []
        for p in sibling_packets:
            tid = str(p.get("task_id") or "")
            if (
                tid in target_dependencies or target_ids.intersection(p.get("depends_on") or [])
                or any(_cohort_path_cluster(path) in target_clusters for path in resolve_effective_task_paths(p))
            ):
                siblings.append(_format_task_context_markdown(p, compact=True))
            else:
                title = " ".join(str(p.get("title") or "").splitlines())
                siblings.append(f"- `{tid}`: {title} (commit `{_landed_commit_sha(p) or 'unknown'}`)")
        sib_md = "\n\n".join(siblings)
        batch_context_xml = (
            f"\n<batch_context>\n"
            f"The following sibling tasks are part of the SAME acceptance batch (for cross-task context ONLY — "
            f"emit JSON `results` ONLY for tasks listed in `<tasks_under_review>`):\n\n"
            f"{sib_md}\n"
            f"</batch_context>\n"
        )

    if task_packets and all(_scoped_spec(extract_task_rereview_meta(pkt)) for pkt in task_packets):
        return (
            f"Review the declared checklists for project `{project_id}` in read-only mode. "
            "Inspect the delivered evidence directly for the listed checks. Do not delegate or start background work.\n"
            f"{batch_context_xml}\n<tasks_under_review>\n{tasks_md}\n</tasks_under_review>\n"
            "Return only schema-valid JSON with one result per task under review."
        )

    rubric_sections: list[str] = []
    if project_rubric_notes:
        rubric_sections.append("\n".join(f"- {note}" for note in project_rubric_notes))
    if rubric_file_content and rubric_file_content.strip():
        rubric_sections.append(rubric_file_content.strip()[:4000])
    project_rubric_xml = ""
    if rubric_sections:
        joined = "\n\n".join(rubric_sections)
        project_rubric_xml = f"\n<project_rubric>\n{joined}\n</project_rubric>\n"

    mechanical_checks_xml = ""
    if mechanical_checks:
        checks_json = json.dumps(list(mechanical_checks), ensure_ascii=False, sort_keys=True)
        mechanical_checks_xml = f"\n<mechanical_checks>\n{checks_json}\n</mechanical_checks>\n"
    prefixes_xml = ""
    if semantic_bucket_prefixes:
        prefixes_json = json.dumps(list(semantic_bucket_prefixes), ensure_ascii=False)
        prefixes_xml = f"\n<semantic_bucket_prefixes>\n{prefixes_json}\n</semantic_bucket_prefixes>\n"

    return (
        f"<role>\n"
        f"You are an independent, high-signal Production Acceptance Judge for project `{project_id}`.\n"
        f"You operate strictly in READ-ONLY mode against the local git checkout in the current working directory.\n"
        f"Your mission is to keep the acceptance gate BOTH honest (zero rubber-stamping of hollow/broken work)\n"
        f"AND fast (zero nitpicking or speculative false alarms that stall engineering velocity).\n"
        f"</role>\n\n"
        f"<verification_protocol>\n"
        f"**Direct, bounded single-pass audit**: Inspect the selected diff and evidence yourself in read-only mode. "
        f"NEVER spawn subagents, timers, schedules, workflows or background tasks. Follow each task's profile and "
        f"round. Use targeted reads for missing evidence. Never trust summaries or commit messages alone.\n"
        f"**Self-falsify every candidate finding**: Check applicable guards, invariants, source evidence and "
        f"sibling changes in <batch_context> for a counterexample to your own claim before reporting it.\n"
        f"</verification_protocol>\n\n"
        f"<anti_false_positive_rules>\n"
        f"- **Zero findings is valid and encouraged**: Never invent hypothetical failures, style/formatting complaints, naming preferences, or out-of-scope refactors to fill the array.\n"
        f"- **Quote-first grounding**: Every finding MUST cite exact `location` (path and line, row or field) "
        f"and verbatim `evidence_quote`. For missing wiring or evidence, quote the inspected caller, schema or "
        f"targeted negative search result. Give the trigger condition, violated AC/contract, concrete impact "
        f"and fix direction in `detail`.\n"
        f"- **Respect prior operator decisions**: If `<tasks_under_review>` lists binding operator decisions, accept those trade-offs as settled policy.\n"
        f"- **Isolate out-of-scope issues**: If you spot a real bug in an unrelated module outside the tasks below, record it in `out_of_scope_proposals` (read-only) — NEVER reject an unrelated task for it.\n"
        f"- Populate `files` on every proposal with the affected repo-relative paths. Use an empty array if no path applies.\n"
        f"</anti_false_positive_rules>\n"
        f"{project_rubric_xml}"
        f"{mechanical_checks_xml}"
        f"{prefixes_xml}"
        f"{batch_context_xml}\n"
        f"<tasks_under_review>\n"
        f"{tasks_md}\n"
        f"</tasks_under_review>\n\n"
        f"<output_contract>\n"
        f"Return ONLY valid JSON matching the provided JSON Schema (no markdown fences, no extra prose).\n"
        f"Include exactly one entry in `results` for every `task_id` listed in `<tasks_under_review>`.\n"
        f"Keep `summary` concise (1–2 sentences in Chinese when natural, citing verified evidence or concrete blocker).\n"
        f"</output_contract>\n"
    )
