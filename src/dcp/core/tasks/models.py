"""Core task domain models, constants, and pure validation helpers."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from ..review_policy import review_pre_land_cfg, review_signoff_cfg
from ..errors import ValidationError
from ..policy import resolve_protected_paths
from ..schema import loads_strict_json, sha256_json, check_safe_relpath, check_text, require
from .typed_dependencies import (
    get_dependency_links,
    get_standalone_reason,
    normalize_dependency_links,
    normalize_standalone_reason,
)

_UNSET: Any = object()

MAX_TASK_TEXT_CHARS = 65536
TASK_CONTEXT_TEXT_LIMIT = MAX_TASK_TEXT_CHARS
TASK_EXCERPT_CHARS = 400
RESUME_STEPS = ("implement", "test", "verify", "land")
MAX_TASK_LABELS = 32
MAX_TASK_LABEL_LEN = 64
MAX_LOCAL_TASK_NUMBER = 2_147_483_000
MAX_EXPLICIT_SEQ_JUMP = 1000
TASK_TEXT_SLOTS: frozenset[str] = frozenset({"description", "issue_body"})
GITHUB_SYNCED_TASK_FIELDS: frozenset[str] = frozenset(
    {"title", "priority", "depends_on", "owned_paths", "acceptance", "labels", "description"}
)
SERVER_RESERVED_CONTEXT_KEYS: frozenset[str] = frozenset(
    {
        "delivery_fence",
        "dependency_resume",
        "released_claim_paths",
        "claim_exclusive_paths",
        "consolidated_into",
        "consolidated_children",
        "completed_via_consolidation",
        "consolidation_open",
        "consolidation_bucket",
        "merged_sources",
        "split_reserved_task_id",
        "pending_split_settlement",
        "issue_create_claim",
        "pending_close_after_bind",
        "github_create_snapshot",
        "merged_pending_settlement",
        "completion_summary",
        "decision_questions",
        "human_decisions",
        "human_notes",
        "github_sync_generation",
        "github_updated_at",
        "last_push_github_updated_at",
        "synced_at",
        "review_reject_count",
        "locked_rework_findings",
        "lock_rework_rounds",
        "auto_converge_rounds_used",
        "root_task_id",
        "rework_chain_depth",
        "rework_arbitration_meta",
        "pre_land_split_override",
        "acceptance_infra_backoff",
        "awaiting_acceptance_since",
        "last_settled_operation_id",
        "owner_gen",
        "claimed_at",
        "last_owner_thread",
        "last_owner_harness",
        "author_principal",
        "recent_commits",
        "cancel_reason",
        "cancelled_at",
        "cancelled_by",
        "source",
        "issue_number",
        "issue_url",
        "github_state",
        "description_cas_sha256",
        "description_bytes",
        "description_excerpt",
        "issue_body_cas_sha256",
        "issue_body_bytes",
        "issue_body_excerpt",
        "issue_body_synced_empty",
        "local_number",
        "local_edit_drift",
        "local_edit_drift_seq",
        "github_pending_close",
        "github_synced_done",
        "github_synced_done_gen",
        "github_synced_at",
        "github_synced_comment_gen",
        "last_github_writeback_at",
        "completion_gen",
        "reopened_locally",
        "sync_github_on_complete",
        "edit_history",
        "goal_alignment",
        "last_acceptance_review",
        "review_feedback",
        "evidence_wait",
        "rework_rebuttals",
        "human_signoff_pending",
        "human_signoff_approved",
        "rework_priority",
        "legacy_task_ids",
        "spec_rev",
        "claim_spec_rev",
        "last_spec_change",
        "decision_id",
        "pre_escalation_snapshot",
        "block_kind",
        "blocked_since",
        "escalation_kind",
        "escalation_meta",
        "exploratory_acceptance",
        "dependency_links",
        "standalone_reason",
        "pause_interrupted_attempt",
        "user_stopped_delivery",
    }
)
SPEC_BUMP_FIELDS: frozenset[str] = frozenset(
    {
        "title",
        "priority",
        "depends_on",
        "dependency_links",
        "owned_paths",
        "acceptance",
        "exploratory_acceptance",
        "description",
    }
)
# Still used by the task lease decision settlement path.
MAX_PATROL_GUIDANCE_ITEMS = 5


def _policy_spec_labels(project_config: Mapping[str, Any] | None) -> set[str]:
    """Return casefolded labels whose mutation alters acceptance, review-routing, or gate policy."""
    out: set[str] = {"acceptance:manual"}
    if not isinstance(project_config, Mapping):
        return out
    acc_rules = review_signoff_cfg(project_config)
    for key in ("require_acceptance_labels", "exempt_labels", "human_signoff_labels"):
        for lbl in acc_rules.get(key) or ():
            if isinstance(lbl, str) and lbl.strip():
                out.add(lbl.strip().casefold())
    pre = review_pre_land_cfg(project_config)
    for lbl in pre.get("exempt_labels") or ():
        if isinstance(lbl, str) and lbl.strip():
            out.add(lbl.strip().casefold())
    for rule in pre.get("profile_routing_rules") or ():
        if isinstance(rule, Mapping):
            for lbl in rule.get("match_labels") or ():
                if isinstance(lbl, str) and lbl.strip():
                    out.add(lbl.strip().casefold())
    gc = project_config.get("goal_catalog")
    if isinstance(gc, Mapping):
        for key in ("gate_scope_labels", "non_gate_labels"):
            for lbl in gc.get(key) or ():
                if isinstance(lbl, str) and lbl.strip():
                    out.add(lbl.strip().casefold())
        for key in ("gate_track_label", "post_gate_track_label"):
            val = gc.get(key)
            if isinstance(val, str) and val.strip():
                out.add(val.strip().casefold())
    return out


def changed_spec_fields(
    diff: dict[str, dict[str, Any]],
    *,
    project_config: Mapping[str, Any] | None = None,
) -> list[str]:
    fields = SPEC_BUMP_FIELDS.intersection(diff)
    if "labels" in diff:
        before = {str(label).strip().casefold() for label in diff["labels"]["before"]}
        after = {str(label).strip().casefold() for label in diff["labels"]["after"]}
        policy_labels = _policy_spec_labels(project_config)
        if any(label.startswith("acceptance:") or label in policy_labels for label in before ^ after):
            fields = fields | {"labels"}
    return sorted(fields)


def clear_claim_metadata(ctx: dict[str, Any]) -> None:
    for key in ("claimed_at", "claim_spec_rev", "released_claim_paths", "claim_exclusive_paths"):
        ctx.pop(key, None)


def get_task_spec_rev(ctx: dict[str, Any] | None) -> int:
    """Return the monotonic task specification revision (defaults to 1)."""
    if not isinstance(ctx, dict):
        return 1
    raw = ctx.get("spec_rev")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        return raw
    return 1


def get_claim_spec_rev(ctx: dict[str, Any] | None) -> int:
    """Return the revision acknowledged by the active claim (defaults to current spec_rev for legacy claims)."""
    cur = get_task_spec_rev(ctx)
    if not isinstance(ctx, dict):
        return cur
    raw = ctx.get("claim_spec_rev")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        return raw
    return cur


def build_spec_status(ctx: dict[str, Any] | None, *, state: str) -> dict[str, Any]:
    """Build consistent spec revision status for heartbeat, context, hooks & land fence."""
    spec_rev = get_task_spec_rev(ctx)
    is_active = state in ("claimed", "verifying")
    acked_rev = get_claim_spec_rev(ctx) if is_active else spec_rev
    raw_change = ctx.get("last_spec_change") if isinstance(ctx, dict) else None
    last_change = dict(raw_change) if isinstance(raw_change, dict) else None
    return {
        "spec_rev": spec_rev,
        "acked_spec_rev": acked_rev,
        "spec_changed": bool(is_active and spec_rev > acked_rev),
        "last_spec_change": last_change,
    }


def bump_task_spec_rev(
    ctx: dict[str, Any],
    *,
    actor: str,
    source: str,
    fields: Iterable[str],
    summary: str,
    now: float,
    state: str | None = None,
) -> int:
    """Atomically increment `spec_rev` and record compact change metadata inside `ctx`.

    For legacy active claims that predate `claim_spec_rev`, lock the pre-bump revision
    as `claim_spec_rev` before incrementing so the active holder reliably observes
    `spec_changed=True` instead of silently inheriting the new revision.
    """
    prev_rev = get_task_spec_rev(ctx)
    raw_claim_rev = ctx.get("claim_spec_rev")
    has_valid_claim_rev = (
        isinstance(raw_claim_rev, int) and not isinstance(raw_claim_rev, bool) and raw_claim_rev >= 1
    )
    is_active_claim = (
        state in ("claimed", "verifying")
        if state is not None
        else (ctx.get("claimed_at") is not None)
    )
    if is_active_claim and not has_valid_claim_rev:
        ctx["claim_spec_rev"] = prev_rev
    new_rev = prev_rev + 1
    ctx["spec_rev"] = new_rev
    clean_fields = sorted({str(f).strip() for f in fields if str(f).strip()})
    ctx["last_spec_change"] = {
        "rev": new_rev,
        "at": float(now),
        "actor": str(actor or "local").strip()[:128] or "local",
        "source": str(source or "task_update").strip()[:64] or "task_update",
        "fields": clean_fields,
        "summary": str(summary or "").strip()[:400],
    }
    return new_rev
_CANONICAL_LOCAL_TASK_ID_RE = re.compile(r"^T-(\d+)\Z")
_PREFIX_TOKEN_RE = re.compile(r"^[A-Z][A-Z0-9]{1,11}\Z")
_SEMANTIC_LOCAL_TASK_ID_RE = re.compile(r"^([A-Z][A-Z0-9]{1,11})-(\d+)\Z")
_GH_TASK_ID_RE = re.compile(r"^gh-(\d+)\Z")
_SAFE_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
RESERVED_TASK_IDS: frozenset[str] = frozenset(
    {"next", "sync-github", "progress", "audit", "batch-status"}
)


def validate_task_id(task_id: str, field_name: str = "task_id") -> str:
    """Validate a URL-safe, non-reserved task identifier."""
    clean = check_text(str(task_id or "").strip(), field_name, max_len=128, allow_whitespace=False)
    if clean.casefold() in RESERVED_TASK_IDS:
        raise ValidationError(f"{field_name} '{clean}' is a reserved route keyword")
    if not _SAFE_TASK_ID_RE.fullmatch(clean):
        raise ValidationError(
            f"{field_name} must start with an ASCII letter/digit and contain only [A-Za-z0-9._-]: {clean!r}"
        )
    return clean


def validate_priority(value: Any) -> int:
    require(type(value) is int and 0 <= value <= 10000, "priority must be an integer between 0 and 10000")
    return value


def validate_max_auto_retries(value: Any) -> int:
    require(type(value) is int and 0 <= value <= 50, "max_auto_retries must be an integer between 0 and 50")
    return value


def normalize_depends_on(raw_deps: Any, *, self_task_id: str | None = None) -> tuple[str, ...]:
    require(isinstance(raw_deps, (list, tuple)), "depends_on must be a list of task IDs")
    out: list[str] = []
    for raw_dep in raw_deps:
        require(isinstance(raw_dep, str), "each depends_on item must be a string")
        dep_id = check_text(raw_dep.strip(), "depends_on", allow_whitespace=False, max_len=128)
        if re.fullmatch(r"#[0-9]+", dep_id):
            dep_id = "gh-" + dep_id[1:]
        if self_task_id and dep_id == self_task_id:
            raise ValidationError(f"task '{self_task_id}' cannot depend on itself")
        if dep_id not in out:
            out.append(dep_id)
    return tuple(out)


def remaining_claim_paths(paths: Iterable[str], context: Mapping[str, Any]) -> tuple[str, ...]:
    """Read the reservation source pinned at claim, even after a policy change."""
    # An explicit empty list means no leases. A missing field identifies an
    # older claim whose planned paths are still its reservations.
    requested = context.get("claim_exclusive_paths", paths)
    released = set(context.get("released_claim_paths") or ())
    return tuple(path for path in requested if path not in released)


def normalize_owned_paths(raw_paths: Any) -> tuple[str, ...]:
    require(isinstance(raw_paths, (list, tuple)), "owned_paths must be a list of relative paths")
    out: list[str] = []
    seen: set[str] = set()
    for raw_p in raw_paths:
        require(isinstance(raw_p, str), "each owned_paths item must be a string")
        norm_p = check_safe_relpath(raw_p.strip(), "owned_path")
        if norm_p not in seen:
            seen.add(norm_p)
            out.append(norm_p)
    return tuple(out)


def compute_path_cluster(norm_path: str) -> str:
    """Group normalized paths by directory, retaining package boundaries in source trees."""
    parts = [part for part in norm_path.split("/") if part and part != "."]
    if len(parts) >= 4 and parts[0] in ("src", "packages", "domains", "services", "libs"):
        return "/".join(parts[:3])
    return "/".join(parts[:2]) or "root"


def normalize_acceptance_items(raw_ac: Any, *, field_name: str = "acceptance") -> tuple[str, ...]:
    require(isinstance(raw_ac, (list, tuple)), f"{field_name} must be a list of strings")
    out: list[str] = []
    for raw_item in raw_ac:
        require(isinstance(raw_item, str), f"each {field_name} item must be a string")
        out.append(check_text(raw_item.strip(), field_name, max_len=500))
    return tuple(out)


def get_exploratory_acceptance(ctx: dict[str, Any] | None) -> tuple[str, ...]:
    """Return normalized optional exploratory/discovery criteria stored in task context."""
    if not isinstance(ctx, dict):
        return ()
    raw = ctx.get("exploratory_acceptance")
    if not isinstance(raw, (list, tuple)):
        return ()
    out: list[str] = []
    for item in raw:
        if isinstance(item, str):
            cleaned = item.strip()
            if cleaned:
                out.append(cleaned)
    return tuple(out)


def acceptance_contract_sha256(
    acceptance: Iterable[str] | None,
    exploratory_acceptance: Iterable[str] | None = None,
) -> str:
    """Return a backward-compatible SHA-256 digest of task acceptance criteria.

    When `exploratory_acceptance` is empty, the digest matches `sha256_json(list(acceptance))`
    so existing review receipts stay valid without re-review.
    """
    hard = [str(x) for x in (acceptance or ())]
    exp = [str(x).strip() for x in (exploratory_acceptance or ()) if isinstance(x, str) and str(x).strip()]
    if not exp:
        return sha256_json(hard)
    return sha256_json({"acceptance": hard, "exploratory_acceptance": exp})


def active_delivery_fence(ctx: dict[str, Any], now: float) -> dict[str, Any] | None:
    fence = ctx.get("delivery_fence")
    if not isinstance(fence, dict) or not str(fence.get("operation_id") or "").strip():
        return None
    # Expiry can end a standalone lease. It cannot establish whether a
    # durable attempt wrote to Git. Only its reconciled outcome releases it.
    if fence.get("delivery_attempt"):
        return fence
    try:
        return fence if float(fence.get("expires_at") or 0) > now else None
    except (TypeError, ValueError):
        return None


def has_active_delivery_fence(
    ctx: dict[str, Any],
    *,
    now: float | None = None,
    allowed_operation_id: str | None = None,
) -> str | None:
    """Return a descriptive block reason if the task holds an active delivery_fence or merged_pending_settlement."""
    if ctx.get("pending_split_settlement"):
        return "pending_split_settlement"
    fence = active_delivery_fence(ctx, time.time() if now is None else now)
    if fence:
        fence_op = str(fence.get("operation_id") or "").strip()
        if not allowed_operation_id or fence_op != allowed_operation_id:
            return f"active delivery_fence ({fence_op or 'in_flight'})"
    pending = ctx.get("merged_pending_settlement")
    if isinstance(pending, dict):
        pend_op = str(pending.get("operation_id") or "").strip()
        if not allowed_operation_id or pend_op != allowed_operation_id:
            return f"merged_pending_settlement ({pend_op or 'pending'})"
    return None

HARNESS_OPTIONS: tuple[str, ...] = (
    "codex",
    "antigravity",
    "claude-code",
    "cursor",
    "human",
)


def resolve_prefix_for_labels(
    labels: Iterable[str] | None,
    prefix_rules: Iterable[dict[str, Any]] | None,
) -> str | None:
    """Resolve a normalized uppercase semantic prefix from project `task_display_prefixes` rules.

    Pure, project-agnostic matcher shared by local task ID allocation, legacy migration, and UI rendering.
    Rules are evaluated in order; the first matching rule with a valid non-reserved prefix wins.
    """
    if not labels or not prefix_rules:
        return None
    task_labels_cf = {
        str(lbl).strip().casefold()
        for lbl in labels
        if isinstance(lbl, str) and str(lbl).strip()
    }
    if not task_labels_cf:
        return None
    for rule in prefix_rules:
        if not isinstance(rule, dict):
            continue
        rlbl = str(rule.get("label") or "").strip().casefold()
        rpre = str(rule.get("prefix") or "").strip().upper()
        if not rlbl or not rpre or rpre == "GH":
            continue
        if not _PREFIX_TOKEN_RE.fullmatch(rpre):
            continue
        if rlbl in task_labels_cf:
            return rpre
    return None


def parse_semantic_local_task_id(task_id: str) -> tuple[str, int] | None:
    """Parse `<PREFIX>-<N>` (uppercase 2-12 char semantic prefix + positive integer) into `(PREFIX, N)`."""
    m = _SEMANTIC_LOCAL_TASK_ID_RE.fullmatch(str(task_id or "").strip())
    if not m:
        return None
    prefix, num_s = m.group(1), m.group(2)
    if prefix == "GH":
        return None
    num = int(num_s)
    if num <= 0 or num > MAX_LOCAL_TASK_NUMBER:
        return None
    return prefix, num


def normalize_task_labels(raw: Any) -> tuple[str, ...]:
    """Validate and deduplicate task labels while preserving exact label spelling and inner spaces."""
    if raw is None:
        return ()
    require(isinstance(raw, (list, tuple)), "labels must be a list of strings")
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        require(isinstance(item, str), "each label must be a string")
        cleaned = item.strip()
        if not cleaned:
            continue
        cleaned = check_text(cleaned, "label", min_len=1, max_len=MAX_TASK_LABEL_LEN, allow_whitespace=True)
        if cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
            if len(out) > MAX_TASK_LABELS:
                raise ValidationError(f"labels count exceeds maximum {MAX_TASK_LABELS}")
    return tuple(out)


def normalize_task_text(raw: Any, label: str = "description") -> str:
    """Validate multiline Markdown task specification text (UTF-8, up to 65,536 chars)."""
    require(type(raw) is str, f"{label} must be a string")
    norm = raw.replace("\r\n", "\n").replace("\r", "\n")
    require(len(norm) <= MAX_TASK_TEXT_CHARS, f"{label} exceeds {MAX_TASK_TEXT_CHARS} characters")
    for ch in norm:
        code = ord(ch)
        if (code < 32 and ch not in ("\n", "\t")) or code == 127:
            raise ValidationError(f"{label} contains forbidden control characters")
    return norm


def sanitize_public_task_context(raw: Any) -> dict[str, Any]:
    """Validate public API/UI task context, rejecting spoofed server-managed keys."""
    if raw is None:
        return {}
    require(isinstance(raw, dict), "context must be a JSON object")
    forbidden = sorted(k for k in raw if str(k) in SERVER_RESERVED_CONTEXT_KEYS)
    if forbidden:
        raise ValidationError(f"context contains server-managed reserved keys: {forbidden}")
    return dict(raw)


def _linked_issue_num_for(task_id: str, ctx: dict[str, Any]) -> int | None:
    issue_num = ctx.get("issue_number")
    if isinstance(issue_num, int) and not isinstance(issue_num, bool) and issue_num > 0:
        return issue_num
    m = _GH_TASK_ID_RE.fullmatch(task_id)
    if m:
        val = int(m.group(1))
        return val if val > 0 else None
    return None


def _is_github_task(task_id: str, ctx: dict[str, Any]) -> bool:
    return _linked_issue_num_for(task_id, ctx) is not None or ctx.get("source") == "github_issue"


def _validate_required_harness(harness: Any) -> str:
    opts = ", ".join(HARNESS_OPTIONS)
    if not isinstance(harness, str) or not harness.strip():
        raise ValidationError(
            f"harness is required when claiming a task (suggested options: {opts})"
        )
    return check_text(harness.strip(), "harness", max_len=64)


def paths_overlap(a: str, b: str) -> bool:
    """Return True if two normalized relative path prefixes overlap (same or ancestor/descendant)."""
    na = a.rstrip("/")
    nb = b.rstrip("/")
    if na in ("", ".") or nb in ("", "."):
        return True
    return na == nb or na.startswith(nb + "/") or nb.startswith(na + "/")


def resolve_shared_non_exclusive_paths(project_config: dict[str, Any]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return explicitly shared prefixes and the paths that must stay exclusive."""
    tasks = project_config.get("tasks")
    shared = tasks.get("shared_non_exclusive_paths") if isinstance(tasks, dict) else None
    if not shared:
        return (), ()
    shared_paths = normalize_owned_paths(shared)
    return shared_paths, resolve_protected_paths(project_config)


def is_shared_non_exclusive_path(
    path: str, *, shared_patterns: Iterable[str], protected_paths: Iterable[str] = (),
) -> bool:
    """Sharing flows down the configured subtree, never across a protected boundary."""
    return any(
        path == prefix.rstrip("/") or path.startswith(prefix.rstrip("/") + "/") or prefix == "."
        for prefix in shared_patterns
    ) and not any(paths_overlap(path, protected) for protected in protected_paths)


def spec_thin_warning(task: TaskRecord) -> str | None:
    body_bytes = max(int(task.context.get(key) or 0) for key in ("description_bytes", "issue_body_bytes"))
    if len(task.owned_paths) >= 5 and body_bytes < 400:
        return "This task covers several paths with a short specification. Clarify the expected outcome if needed."
    return None


def _task_labels(task: TaskRecord) -> set[str]:
    """Return normalized lowercase label set for generic filtering (includes `env:<tag>` alias)."""
    labels: set[str] = set()
    for lbl in task.context.get("labels") or ():
        s = str(lbl).strip().lower()
        if s:
            labels.add(s)
    env_v = task.context.get("env_tag")
    if isinstance(env_v, str) and env_v.strip():
        labels.add(f"env:{env_v.strip().lower()}")
    return labels


def _matches_label_filters(
    task: TaskRecord,
    match_labels: tuple[str, ...] = (),
    avoid_labels: tuple[str, ...] = (),
) -> bool:
    if not match_labels and not avoid_labels:
        return True
    t_lbls = _task_labels(task)
    if match_labels:
        req = {str(x).strip().lower() for x in match_labels if str(x).strip()}
        if req and not req.issubset(t_lbls):
            return False
    if avoid_labels:
        bad = {str(x).strip().lower() for x in avoid_labels if str(x).strip()}
        if bad and (t_lbls & bad):
            return False
    return True


@dataclass(frozen=True)
class TaskSpec:
    task_id: str = ""
    title: str = ""
    priority: int = 100
    depends_on: tuple[str, ...] = ()
    owned_paths: tuple[str, ...] = ()
    acceptance: tuple[str, ...] = ()
    exploratory_acceptance: tuple[str, ...] = ()
    dependency_links: tuple[dict[str, Any], ...] = ()
    standalone_reason: str | None = None
    context: dict[str, Any] = field(default_factory=dict)
    max_auto_retries: int = 3
    description: str = ""
    labels: tuple[str, ...] = ()


def github_create_snapshot(task: TaskRecord) -> dict[str, str | None]:
    return {
        **{field: sha256_json(getattr(task, field)) for field in GITHUB_SYNCED_TASK_FIELDS
           if field not in ("labels", "description")},
        "labels": sha256_json(sorted(task.context.get("labels") or [])),
        "description": task.context.get("description_cas_sha256"),
    }


@dataclass(frozen=True)
class TaskRecord:
    project_id: str
    task_id: str
    title: str
    priority: int
    state: str
    depends_on: tuple[str, ...]
    owned_paths: tuple[str, ...]
    acceptance: tuple[str, ...]
    context: dict[str, Any]
    owner_thread: str | None
    pr_aggregate: str | None
    failure_count: int
    max_auto_retries: int
    escalation_reason: str | None
    created_at: float
    updated_at: float
    blocked_reason: str | None = None
    defer_until: float | None = None
    claim_token: str | None = None
    claim_lease_until: float | None = None
    local_number: int | None = None

    # None denotes an originally unrestricted specification. The legacy owned_paths
    # field in a reservation snapshot may be empty even for a scoped task.
    delivery_scope: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if self.delivery_scope is None and self.owned_paths:
            object.__setattr__(self, "delivery_scope", self.owned_paths)

    @classmethod
    def from_row(cls, row: Any) -> TaskRecord:
        keys = row.keys()
        return cls(
            project_id=row["project_id"],
            task_id=row["task_id"],
            title=row["title"],
            priority=int(row["priority"]),
            state=row["state"],
            depends_on=tuple(loads_strict_json(row["depends_on_json"])),
            owned_paths=tuple(loads_strict_json(row["owned_paths_json"])),
            acceptance=tuple(loads_strict_json(row["acceptance_json"])),
            context=loads_strict_json(row["context_json"]),
            owner_thread=row["owner_thread"],
            pr_aggregate=row["pr_aggregate"],
            failure_count=int(row["failure_count"]),
            max_auto_retries=int(row["max_auto_retries"]),
            escalation_reason=row["escalation_reason"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            blocked_reason=row["blocked_reason"] if "blocked_reason" in keys else None,
            defer_until=float(row["defer_until"]) if "defer_until" in keys and row["defer_until"] is not None else None,
            claim_token=row["claim_token"] if "claim_token" in keys else None,
            claim_lease_until=(
                float(row["claim_lease_until"])
                if "claim_lease_until" in keys and row["claim_lease_until"] is not None
                else None
            ),
            local_number=(
                int(row["local_number"])
                if "local_number" in keys and row["local_number"] is not None
                else None
            ),
        )

    def reservation_snapshot(self) -> TaskRecord:
        """Keep owned_paths as the remaining working set for legacy reservation readers."""
        if ("claim_exclusive_paths" not in self.context
                and self.context.get("released_claim_paths") and self._holds_claim):
            return replace(self, owned_paths=self.reserved_paths)
        return self

    @property
    def _holds_claim(self) -> bool:
        from .fsm import is_claim_holding_task

        return is_claim_holding_task(self.state, self.context, owner_thread=self.owner_thread, claim_token=self.claim_token)

    @property
    def planned_paths(self) -> tuple[str, ...]:
        """The explicit task plan survives releases, including legacy receipts."""
        return self.delivery_scope if self.delivery_scope is not None else self.owned_paths

    @property
    def reserved_paths(self) -> tuple[str, ...]:
        held = remaining_claim_paths(self.planned_paths, self.context) if self._holds_claim else ()
        fence = self.context.get("delivery_fence") or {}
        if isinstance(fence, dict) and fence.get("delivery_attempt"):
            return tuple(dict.fromkeys((*held, *fence.get("exclusive_paths", ()), *fence.get("shared_paths", ()))))
        return held

    @property
    def exploratory_acceptance(self) -> tuple[str, ...]:
        return get_exploratory_acceptance(self.context)

    @property
    def dependency_links(self) -> tuple[dict[str, Any], ...]:
        return get_dependency_links(self.context)

    @property
    def standalone_reason(self) -> str | None:
        return get_standalone_reason(self.context)

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "task_id": self.task_id,
            "title": self.title,
            "priority": self.priority,
            "state": self.state,
            "depends_on": list(self.depends_on),
            "dependency_links": list(self.dependency_links),
            "standalone_reason": self.standalone_reason,
            "owned_paths": list(self.owned_paths),
            "delivery_scope": list(self.delivery_scope) if self.delivery_scope else None,
            "reserved_paths": list(self.reserved_paths),
            "acceptance": list(self.acceptance),
            "exploratory_acceptance": list(self.exploratory_acceptance),
            "context": self.context,
            "owner_thread": self.owner_thread,
            "pr_aggregate": self.pr_aggregate,
            "failure_count": self.failure_count,
            "max_auto_retries": self.max_auto_retries,
            "escalation_reason": self.escalation_reason,
            "blocked_reason": self.blocked_reason,
            "defer_until": self.defer_until,
            "claim_token": self.claim_token,
            "claim_lease_until": self.claim_lease_until,
            "local_number": self.local_number,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
