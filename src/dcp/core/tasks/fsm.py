"""Authoritative Task Lifecycle Finite State Machine (FSM) and cross-surface wiring contract.

Single source of truth for:
- Canonical task states (`TASK_STATES`), terminal/active subsets, and sub-state taxonomies
  (`BLOCK_KINDS`, `ESCALATION_KINDS`, `DECISION_ACTIONS`).
- Every legal transition/operation edge and which actors/surfaces must wire it
  (`agent_cli`, `operator_ui`, `system_worker`).
- Pure validation and DAG root-cause analysis helpers shared across Core, Patrol, and UI
  (e.g. `compute_goal_blocked_heads`) so no layer drifts or duplicates state logic.
"""

from __future__ import annotations

import math
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from sqlite3 import Connection
from typing import TYPE_CHECKING, Any, Literal, TypedDict

from ..review_policy import review_post_land_cfg, review_signoff_cfg
from ..errors import ValidationError
from ..projects import ProjectRegistry, ProjectSpec
from ..schema import check_text, require, sha256_json
from .models import TaskRecord, acceptance_contract_sha256, get_task_spec_rev
from .typed_dependencies import evaluate_completion_dependencies

if TYPE_CHECKING:
    from .board import TaskBoard


@dataclass
class CompletionRequirements:
    """Project-specific facts about the current task and its catalog bindings."""

    unaccepted: list[str] = field(default_factory=list)
    bound_ids: list[str] = field(default_factory=list)
    unfinished_siblings: bool = False
    waiting_siblings: list[str] = field(default_factory=list)
    catalog_missing: bool = False
    manual: bool = False
    signoff: bool = False
    consolidated: bool = False
    child_blockers: list[str] = field(default_factory=list)
    rule: dict[str, Any] = field(default_factory=dict)
    unsatisfied_acceptance_deps: list[dict[str, Any]] = field(default_factory=list)
    unsatisfied_conditional_deps: list[dict[str, Any]] = field(default_factory=list)


CompletionResolver = Callable[[Connection, "TaskBoard", ProjectSpec, TaskRecord], CompletionRequirements]


def review_snapshot_fingerprint(snapshot: dict[str, Any]) -> str:
    return sha256_json({
        "commit_sha": str(snapshot.get("commit_sha") or ""),
        "description_cas_sha256": snapshot.get("description_cas_sha256") or None,
        "issue_body_cas_sha256": snapshot.get("issue_body_cas_sha256") or None,
        "acceptance_sha256": snapshot.get("acceptance_sha256") or None,
        "node_ids": sorted(str(x).strip() for x in snapshot.get("node_ids") or () if str(x).strip()),
    })


def current_acceptance_pass(task: TaskRecord, bound_ids: list[str], *, sibling_node: str | None = None) -> bool:
    """Check the reviewed contract even after the catalog has awarded the reviewed nodes."""
    ctx = task.context
    review = ctx.get("last_acceptance_review")
    if (task.state not in ("awaiting_acceptance", "escalated") or not isinstance(review, dict)
            or review.get("verdict") != "pass" or review.get("infra_retryable")):
        return False
    if "spec_rev" in review and review["spec_rev"] != get_task_spec_rev(ctx):
        return False
    comp = ctx.get("completion_summary") or {}
    snapshot = {
        "commit_sha": comp.get("commit_sha") or (comp.get("independent_review") or {}).get("commit_sha"),
        "description_cas_sha256": ctx.get("description_cas_sha256"),
        "issue_body_cas_sha256": ctx.get("issue_body_cas_sha256"),
        "acceptance_sha256": acceptance_contract_sha256(task.acceptance, task.exploratory_acceptance),
    }
    # Older receipts stored only the digest. Accept a reconstructible match.
    candidates = [review["node_ids"]] if "node_ids" in review else [bound_ids, []]
    return any(
        isinstance(ids, list) and (sibling_node is None or sibling_node in ids)
        and review.get("review_fingerprint") == review_snapshot_fingerprint({**snapshot, "node_ids": ids})
        for ids in candidates
    )


@dataclass
class CompletionDecision:
    blockers: list[str]
    requirements: CompletionRequirements
    review_scope: str

    def summary(self) -> dict[str, Any]:
        return {
            "acceptance_blocker": self.blockers[0] if self.blockers else None,
            "awaiting_goal_items": self.requirements.unaccepted,
            "review_scope": self.review_scope,
            **({"acceptance_rule": self.requirements.rule} if self.requirements.rule.get("requires_acceptance") else {}),
            **(
                {"unsatisfied_acceptance_dependencies": self.requirements.unsatisfied_acceptance_deps}
                if self.requirements.unsatisfied_acceptance_deps
                else {}
            ),
            **(
                {"unsatisfied_conditional_dependencies": self.requirements.unsatisfied_conditional_deps}
                if self.requirements.unsatisfied_conditional_deps
                else {}
            ),
        }


def waiver_contract_fingerprint(task: TaskRecord) -> str:
    ctx = task.context
    return sha256_json([
        task.title, task.owned_paths, task.depends_on, task.priority, task.acceptance, task.exploratory_acceptance,
        get_task_spec_rev(ctx), {k: ctx.get(k) for k in (
            "description_cas_sha256", "issue_body_cas_sha256", "description", "issue_body", "labels",
            "locked_rework_findings", "review_feedback", "locked_rework_version", "review_reject_count",
        )},
    ])


def waiver_policy_sha256(spec: ProjectSpec) -> str:
    return sha256_json([spec.adapter, spec.provider, spec.default_branch, {key: spec.config.get(key) for key in (
        "review", "verify", "merge", "goal_catalog",
    )}])


def task_completion_holds(task: TaskRecord, *, decision_id: str | None = None) -> list[str]:
    """Outstanding task-local holds shared by direct, consolidated and sibling settlement."""
    ctx = task.context
    holds = []
    if ctx.get("pending_split_settlement") or ctx.get("split_reserved_task_id"):
        holds.append("split_reservation")
    if ctx.get("evidence_wait"):
        holds.append("evidence_wait")
    if isinstance(ctx.get("human_signoff_pending"), dict):
        holds.append("requires_human_signoff")
    settling_decision = task.state == "escalated" and decision_id and ctx.get("decision_id") == decision_id
    if (ctx.get("decision_id") or ctx.get("decision_questions")) and not settling_decision:
        holds.append("pending_decision")
    return holds


def completion_review_scope(config: dict[str, Any]) -> str:
    cfg = review_post_land_cfg(config)
    scope = str(cfg.get("review_scope") or "").strip().lower()
    if scope in ("all", "goal_only"):
        return scope
    return "all" if cfg.get("require_review_on_land") else "goal_only"


def evaluate_task_completion(
    conn: Connection, board: TaskBoard, project_id: str, task_id: str, *,
    resolve: CompletionResolver | None = None,
    source: Literal["task", "manual_complete", "gated_land", "external_close", "closed_import", "split_arbitration"] = "task",
    candidate_pass: bool = False, decision_id: str | None = None, has_unaccepted_goal: bool = False,
) -> CompletionDecision:
    """Decide eligibility under the write lock held through settlement and dependent release."""
    task = board.get(project_id, task_id, conn=conn)
    project = conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone()
    spec = ProjectRegistry._row_to_project(project).spec
    ctx = task.context
    cfg = review_post_land_cfg(spec.config)
    scope = completion_review_scope(spec.config)
    if resolve is None:
        # Storage-only callers cannot certify external catalog or rule inputs.
        alignment = ctx.get("goal_alignment") or {}
        facts = CompletionRequirements(
            unaccepted=[str(it.get("code") or it["id"]) for it in alignment.get("unaccepted_items") or ()],
            bound_ids=list(alignment.get("all_bound_ids") or ()),
            catalog_missing="goal_catalog" in spec.config,
            rule={"requires_acceptance": bool(review_signoff_cfg(spec.config))},
            manual=(task_id in (cfg.get("manual_acceptance_tasks") or ())
                    or "acceptance:manual" in {str(x).casefold() for x in ctx.get("labels") or ()}),
        )
    else:
        facts = resolve(conn, board, spec, task)
    gated_land = source == "gated_land"
    arbitration_approved = source == "split_arbitration"
    blockers = task_completion_holds(task, decision_id=decision_id)
    dep_eval = evaluate_completion_dependencies(conn, project_id, task)
    facts.unsatisfied_acceptance_deps = dep_eval["unsatisfied_acceptance"]
    facts.unsatisfied_conditional_deps = dep_eval["unsatisfied_conditional"]
    if facts.unsatisfied_acceptance_deps and "acceptance_dependencies" not in blockers:
        blockers.append("acceptance_dependencies")
    if facts.unsatisfied_conditional_deps and "conditional_dependencies" not in blockers:
        blockers.append("conditional_dependencies")
    if arbitration_approved and "requires_human_signoff" in blockers:
        blockers.remove("requires_human_signoff")
    blockers.extend(b for b in facts.child_blockers if b not in blockers)
    comp = ctx.get("completion_summary") or {}
    passed = current_acceptance_pass(task, facts.bound_ids)
    approval = ctx.get("human_signoff_approved") or {}
    signed = passed and approval.get("review_fingerprint") == ctx["last_acceptance_review"].get("review_fingerprint")
    requires_signoff = facts.signoff or ctx.get("requires_human_signoff")
    if requires_signoff and not (signed or arbitration_approved) and "requires_human_signoff" not in blockers:
        blockers.append("requires_human_signoff")
    if facts.manual and not (signed or arbitration_approved):
        blockers.append("manual_acceptance")
    if facts.waiting_siblings or (gated_land and facts.unfinished_siblings):
        blockers.append("waiting_siblings")
    catalog_cfg = spec.config.get("goal_catalog")
    if source != "manual_complete" or (isinstance(catalog_cfg, dict) and catalog_cfg.get("require_explicit_catalog_accept")):
        if facts.catalog_missing:
            blockers.append("goal_catalog_unavailable")
        if facts.unaccepted or has_unaccepted_goal:
            blockers.append("unaccepted_goal")
    previous_blocker = comp.get("acceptance_blocker")
    needs_review = (
        scope == "all" or gated_land
        or comp.get("post_land_review_required") or previous_blocker in ("independent_review", "consolidated_children")
        or ctx.get("last_acceptance_review") or ctx.get("review_feedback")
        or (source == "external_close" and task.state == "awaiting_acceptance" and not facts.bound_ids)
    )
    if gated_land and facts.consolidated:
        blockers.append("consolidated_children")
    historical = source == "closed_import" and (spec.config.get("github_sync") or {}).get("allow_historical_closed_import") is True
    if not (passed or historical or arbitration_approved):
        if needs_review and not (gated_land and candidate_pass):
            blockers.append("independent_review")
        if facts.rule.get("requires_acceptance"):
            blockers.append("acceptance_rule")
    return CompletionDecision(blockers, facts, scope)


TASK_STATES: tuple[str, ...] = (
    "pending",
    "ready",
    "claimed",
    "verifying",
    "awaiting_acceptance",
    "blocked",
    "escalated",
    "done",
    "cancelled",
)
TASK_STATE_SET: frozenset[str] = frozenset(TASK_STATES)
TERMINAL_TASK_STATES: frozenset[str] = frozenset({"done", "cancelled"})
NON_TERMINAL_TASK_STATES: frozenset[str] = frozenset(s for s in TASK_STATES if s not in TERMINAL_TASK_STATES)
ACTIVE_TASK_STATES: frozenset[str] = frozenset({"claimed", "verifying"})
REWORK_DISPLAY_STATES = ACTIVE_TASK_STATES | {"ready", "escalated"}
LEASE_HOLDING_STATES: frozenset[str] = frozenset({"claimed", "verifying"})

BLOCK_KINDS: tuple[str, ...] = ("external_wait", "parked")
BLOCK_KIND_SET: frozenset[str] = frozenset(BLOCK_KINDS)
DEFAULT_BLOCK_KIND = "external_wait"
DISALLOWED_DECISION_BLOCK_KINDS: frozenset[str] = frozenset(
    {"decision_needed", "needs_decision", "human_decision", "approval_needed"}
)

ESCALATION_KINDS: tuple[str, ...] = (
    "human_decision",
    "human_signoff",
    "rework_arbitration",
    "retry_exhausted",
)
ESCALATION_KIND_SET: frozenset[str] = frozenset(ESCALATION_KINDS)
DEFAULT_ESCALATION_KIND = "human_decision"
SERVER_ONLY_ESCALATION_KINDS: frozenset[str] = frozenset(
    {"human_signoff", "rework_arbitration"}
)

ESCALATION_SOURCE_KINDS: tuple[str, ...] = (
    "session",
    "acceptance",
    "ui",
    "api",
    "system",
)
ESCALATION_SOURCE_KIND_SET: frozenset[str] = frozenset(ESCALATION_SOURCE_KINDS)
_ESCALATION_HARNESS_LABELS: dict[str, str] = {
    "codex": "Codex",
    "antigravity": "Antigravity",
    "claude-code": "Claude Code",
    "cursor": "Cursor",
    "human": "Human",
}

PRE_LAND_WAIVER_ACTIONS = ("waive_pre_land", "allow_land_direct")


DECISION_ACTIONS: tuple[str, ...] = (
    *PRE_LAND_WAIVER_ACTIONS,
    "requeue",
    "apply_guidance_and_requeue",
    "approve_and_unblock",
    "block_and_release_lease",
    "keep_current_plan",
    "cancel_task",
    "complete",
    "approve_accept",
    "accept_and_split_followup",
    "allow_land_and_split_followup",
    "lock_rework_checklist",
    "rerun_acceptance",
)
DECISION_ACTION_SET: frozenset[str] = frozenset(DECISION_ACTIONS)
OPERATOR_PRIVILEGED_DECISION_ACTIONS: frozenset[str] = frozenset(
    {"approve_accept", "accept_and_split_followup", "allow_land_and_split_followup", *PRE_LAND_WAIVER_ACTIONS}
)
OPTION_PROMOTABLE_DECISION_ACTIONS: frozenset[str] = frozenset(
    {
        "apply_guidance_and_requeue",
        "approve_and_unblock",
        "block_and_release_lease",
        "keep_current_plan",
        "lock_rework_checklist",
        "cancel_task",
        "rerun_acceptance",
    }
)
SAFE_ESCALATION_OPTION_ACTIONS: frozenset[str] = frozenset(
    {
        "requeue",
        "apply_guidance_and_requeue",
        "approve_and_unblock",
        "block_and_release_lease",
        "keep_current_plan",
        "cancel_task",
        "rerun_acceptance",
    }
)

FSM_ACTORS: tuple[str, ...] = ("agent_cli", "operator_ui", "system_worker")


@dataclass(frozen=True)
class TaskTransitionSpec:
    """Declarative specification of a single task lifecycle action and its surface bindings."""

    name: str
    from_states: tuple[str, ...]
    to_states: tuple[str, ...]
    mutates_state: bool
    actors: tuple[str, ...]
    api_endpoint: str | None = None
    cli_subcommand: str | None = None
    ui_endpoint: str | None = None
    may_notify_operator: bool = False
    summary: str = ""


TASK_FSM_TRANSITIONS: tuple[TaskTransitionSpec, ...] = (
    TaskTransitionSpec(
        name="create",
        from_states=(),
        to_states=("pending", "ready", "blocked"),
        mutates_state=True,
        actors=("agent_cli", "operator_ui", "system_worker"),
        api_endpoint="POST /v1/projects/{pid}/tasks",
        cli_subcommand="add",
        ui_endpoint="POST /ui/api/projects/{pid}/tasks",
        summary="Create a new task in pending/ready (or atomically blocked with block_kind).",
    ),
    TaskTransitionSpec(
        name="update_spec",
        from_states=tuple(TASK_STATES),
        to_states=tuple(TASK_STATES),
        mutates_state=False,
        actors=("agent_cli", "operator_ui", "system_worker"),
        api_endpoint="PATCH /v1/projects/{pid}/tasks/{tid}",
        cli_subcommand="update",
        ui_endpoint="PATCH /ui/api/projects/{pid}/tasks/{tid}",
        summary="Update task fields, labels, or dependencies (may reconcile pending<->ready).",
    ),
    TaskTransitionSpec(
        name="note",
        from_states=tuple(TASK_STATES),
        to_states=tuple(TASK_STATES),
        mutates_state=False,
        actors=("agent_cli",),
        api_endpoint="POST /v1/projects/{pid}/tasks/{tid}/notes",
        cli_subcommand="note",
        summary="Append an audited worklog note or advisory guidance without mutating state.",
    ),
    TaskTransitionSpec(
        name="consolidate",
        from_states=("ready",),
        to_states=("blocked",),
        mutates_state=True,
        actors=("agent_cli",),
        api_endpoint="POST /v1/projects/{pid}/tasks/consolidate",
        cli_subcommand="consolidate",
        summary="Group compatible ready tasks under an umbrella task.",
    ),
    TaskTransitionSpec(
        name="claim",
        from_states=("ready",),
        to_states=("claimed",),
        mutates_state=True,
        actors=("agent_cli", "operator_ui", "system_worker"),
        api_endpoint="POST /v1/projects/{pid}/tasks/{tid}/claim",
        ui_endpoint="POST /ui/api/projects/{pid}/tasks/{tid}/claim",
        cli_subcommand="claim",
        summary="Acquire exclusive path leases and claim_token to begin execution.",
    ),
    TaskTransitionSpec(
        name="heartbeat",
        from_states=("claimed", "escalated"),
        to_states=("claimed", "escalated"),
        mutates_state=False,
        actors=("agent_cli",),
        api_endpoint="POST /v1/projects/{pid}/tasks/{tid}/heartbeat",
        cli_subcommand="heartbeat",
        summary="Renew active claim lease and inspect spec_rev drift.",
    ),
    TaskTransitionSpec(
        name="observe_paths",
        from_states=("claimed",),
        to_states=("claimed",),
        mutates_state=False,
        actors=("agent_cli",),
        api_endpoint="POST /v1/projects/{pid}/tasks/{tid}/path-observations",
        cli_subcommand="context",
        summary="Report advisory paths from author context, heartbeat or land without editing the task plan.",
    ),
    TaskTransitionSpec(
        name="ack_spec",
        from_states=("claimed", "verifying"),
        to_states=("claimed", "verifying"),
        mutates_state=False,
        actors=("agent_cli",),
        api_endpoint="POST /v1/projects/{pid}/tasks/{tid}/ack-spec",
        cli_subcommand="ack",
        summary="Acknowledge latest spec_rev on an active claim.",
    ),
    TaskTransitionSpec(
        name="release_paths",
        from_states=("claimed",),
        to_states=("claimed",),
        mutates_state=False,
        actors=("agent_cli",),
        api_endpoint="POST /v1/projects/{pid}/tasks/{tid}/release-paths",
        cli_subcommand="release-paths",
        summary="Surrender finished owned_paths leases while remaining claimed.",
    ),
    TaskTransitionSpec(
        name="evidence_wait",
        from_states=("awaiting_acceptance", "done"),
        to_states=("awaiting_acceptance", "done"),
        mutates_state=False,
        actors=("agent_cli",),
        api_endpoint="POST /v1/projects/{pid}/tasks/{tid}/evidence-wait",
        cli_subcommand="evidence-wait",
        summary="Record structured post-landing runtime evidence wait metadata without holding code leases.",
    ),
    TaskTransitionSpec(
        name="record_rebuttal",
        from_states=("ready", "claimed", "verifying", "awaiting_acceptance", "escalated"),
        to_states=("ready", "claimed", "verifying", "awaiting_acceptance", "escalated"),
        mutates_state=False,
        actors=("agent_cli",),
        api_endpoint="POST /v1/projects/{pid}/tasks/{tid}/rebuttals",
        cli_subcommand="rebuttal",
        summary="Attach structured evidence rebutting a locked acceptance finding.",
    ),
    TaskTransitionSpec(
        name="complete",
        from_states=("pending", "ready", "claimed", "verifying", "awaiting_acceptance", "blocked", "escalated", "done"),
        to_states=("awaiting_acceptance", "done"),
        mutates_state=True,
        actors=("agent_cli", "operator_ui", "system_worker"),
        api_endpoint="POST /v1/projects/{pid}/tasks/{tid}/complete",
        cli_subcommand="complete",
        ui_endpoint="POST /ui/api/projects/{pid}/tasks/{tid}/complete",
        may_notify_operator=True,
        summary="Submit task completion (enters awaiting_acceptance if acceptance policy requires review, else done).",
    ),
    TaskTransitionSpec(
        name="fail",
        from_states=("pending", "ready", "claimed", "verifying", "awaiting_acceptance", "blocked", "escalated"),
        to_states=("pending", "ready", "claimed", "verifying", "awaiting_acceptance", "blocked", "escalated"),
        mutates_state=True,
        actors=("system_worker",),
        api_endpoint="POST /v1/projects/{pid}/tasks/{tid}/fail",
        may_notify_operator=True,
        summary="Increment failure_count and auto-escalate once max_auto_retries is exhausted.",
    ),
    TaskTransitionSpec(
        name="requeue",
        from_states=("pending", "ready", "claimed", "verifying", "awaiting_acceptance", "blocked", "escalated", "done", "cancelled"),
        to_states=("pending", "ready", "awaiting_acceptance"),
        mutates_state=True,
        actors=("agent_cli", "operator_ui", "system_worker"),
        api_endpoint="POST /v1/projects/{pid}/tasks/{tid}/requeue",
        cli_subcommand="requeue",
        ui_endpoint="POST /ui/api/projects/{pid}/tasks/{tid}/requeue",
        summary="Release leases and return task to ready/pending (or reopen terminal task; clears infra backoff in awaiting_acceptance).",
    ),
    TaskTransitionSpec(
        name="block",
        from_states=("pending", "ready", "claimed"),
        to_states=("blocked",),
        mutates_state=True,
        actors=("agent_cli", "operator_ui"),
        api_endpoint="POST /v1/projects/{pid}/tasks/{tid}/block",
        cli_subcommand="block",
        ui_endpoint="POST /ui/api/projects/{pid}/tasks/{tid}/block",
        summary="Park task in blocked state with explicit block_kind (external_wait | parked) and optional defer_until.",
    ),
    TaskTransitionSpec(
        name="unblock",
        from_states=("blocked",),
        to_states=("pending", "ready"),
        mutates_state=True,
        actors=("agent_cli", "operator_ui", "system_worker"),
        api_endpoint="POST /v1/projects/{pid}/tasks/{tid}/unblock",
        cli_subcommand="unblock",
        ui_endpoint="POST /ui/api/projects/{pid}/tasks/{tid}/unblock",
        summary="Clear external blocker and return task to ready/pending (preserving failure_count).",
    ),
    TaskTransitionSpec(
        name="escalate",
        from_states=("pending", "ready", "claimed", "verifying", "awaiting_acceptance", "blocked", "escalated"),
        to_states=("escalated",),
        mutates_state=True,
        actors=("agent_cli", "operator_ui", "system_worker"),
        api_endpoint="POST /v1/projects/{pid}/tasks/{tid}/escalate",
        cli_subcommand="escalate",
        ui_endpoint="POST /ui/api/projects/{pid}/tasks/{tid}/escalate",
        may_notify_operator=True,
        summary="Escalate any non-terminal task to human decision inbox with structured options and operator notification.",
    ),
    TaskTransitionSpec(
        name="submit_decision",
        from_states=("escalated", "pending", "ready", "claimed", "verifying", "awaiting_acceptance", "blocked"),
        to_states=("pending", "ready", "claimed", "blocked", "awaiting_acceptance", "done", "cancelled"),
        mutates_state=True,
        actors=("agent_cli", "operator_ui"),
        api_endpoint="POST /v1/projects/{pid}/tasks/{tid}/decision",
        cli_subcommand="decision",
        ui_endpoint="POST /ui/api/projects/{pid}/tasks/{tid}/decision",
        summary="Settle a human decision with CAS fencing (approve_and_unblock, requeue, cancel_task, block_and_release_lease, signoff, arbitration).",
    ),
    TaskTransitionSpec(
        name="cancel",
        from_states=("pending", "ready", "claimed", "verifying", "awaiting_acceptance", "blocked", "escalated"),
        to_states=("cancelled",),
        mutates_state=True,
        actors=("agent_cli", "operator_ui"),
        api_endpoint="POST /v1/projects/{pid}/tasks/{tid}/cancel",
        cli_subcommand="cancel",
        ui_endpoint="POST /ui/api/projects/{pid}/tasks/{tid}/cancel",
        summary="Cancel a non-terminal task, release leases, and unconsolidate any consolidated children.",
    ),
)

TASK_FSM_BY_NAME: dict[str, TaskTransitionSpec] = {spec.name: spec for spec in TASK_FSM_TRANSITIONS}


def get_transition_spec(name: str) -> TaskTransitionSpec:
    spec = TASK_FSM_BY_NAME.get(name)
    if spec is None:
        raise KeyError(f"unknown task FSM transition: {name!r}")
    return spec


def can_transition(action: str, current_state: str) -> bool:
    """Return True iff `current_state` is an allowed source state for FSM `action`."""
    spec = get_transition_spec(action)
    return current_state in spec.from_states


def is_claim_holding_task(
    state: str, context: Mapping[str, Any], *, owner_thread: str | None, claim_token: str | None,
) -> bool:
    """Include escalations only while the original claim is reserved for a decision."""
    snapshot = context.get("pre_escalation_snapshot")
    return state in LEASE_HOLDING_STATES or (
        state == "escalated" and bool(owner_thread and claim_token)
        and isinstance(snapshot, dict) and snapshot.get("preserve_claim") is True
    )


def normalize_block_kind(raw: Any, *, default: str = DEFAULT_BLOCK_KIND) -> str:
    """Validate and normalize `block_kind` (`external_wait` | `parked`).

    Explicitly rejects decision-request intents so human decisions are never buried in `blocked`.
    """
    if raw is None:
        return default
    if not isinstance(raw, str):
        raise ValidationError("block_kind must be a string")
    cleaned = raw.strip().lower()
    if not cleaned:
        return default
    if cleaned in DISALLOWED_DECISION_BLOCK_KINDS:
        raise ValidationError(
            f"block_kind={cleaned!r} is disallowed on 'blocked' state; escalate the task via "
            "`dcp task escalate` (or POST /escalate) so it enters the human decision inbox"
        )
    if cleaned not in BLOCK_KIND_SET:
        raise ValidationError(
            f"invalid block_kind {raw!r}; choose one of: {', '.join(BLOCK_KINDS)}"
        )
    return cleaned


def normalize_escalation_kind(
    raw: Any,
    *,
    default: str = DEFAULT_ESCALATION_KIND,
    allow_server_only: bool = True,
) -> str:
    """Validate and normalize `escalation_kind`."""
    if raw is None:
        return default
    if not isinstance(raw, str):
        raise ValidationError("escalation_kind must be a string")
    cleaned = raw.strip().lower()
    if not cleaned:
        return default
    if cleaned not in ESCALATION_KIND_SET:
        raise ValidationError(
            f"invalid escalation_kind {raw!r}; choose one of: {', '.join(ESCALATION_KINDS)}"
        )
    if not allow_server_only and cleaned in SERVER_ONLY_ESCALATION_KINDS:
        raise ValidationError(
            f"escalation_kind={cleaned!r} is server-managed and cannot be set via public /escalate"
        )
    return cleaned


def normalize_decision_action(raw: Any, *, default: str = "requeue") -> str:
    """Validate and normalize a decision action against `DECISION_ACTIONS`."""
    if raw is None:
        return default
    if not isinstance(raw, str):
        raise ValidationError("decision action must be a string")
    cleaned = raw.strip().lower()
    if not cleaned:
        return default
    if cleaned not in DECISION_ACTION_SET:
        raise ValidationError(
            f"invalid decision action {raw!r}; choose one of: {', '.join(DECISION_ACTIONS)}"
        )
    return cleaned


def normalize_decision_questions(
    raw: Any,
    *,
    allowed_option_actions: frozenset[str] = DECISION_ACTION_SET,
) -> list[dict[str, Any]]:
    """Validate structured `decision_questions` while preserving backward-compatible optional keys."""
    require(isinstance(raw, list) and len(raw) <= 6, "questions must be a list of at most 6 items")
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(raw):
        require(isinstance(item, dict), f"questions[{idx}] must be an object")
        q_text = check_text(str(item.get("question") or "").strip(), f"questions[{idx}].question", max_len=400)
        q_id = str(item.get("id") or f"q{idx + 1}").strip()[:64] or f"q{idx + 1}"
        norm_q: dict[str, Any] = {k: v for k, v in item.items() if k not in ("id", "question", "options")}
        norm_q["id"] = q_id
        norm_q["question"] = q_text
        if "multi_select" in norm_q:
            norm_q["multi_select"] = bool(norm_q["multi_select"])
        raw_opts = item.get("options")
        if raw_opts is not None:
            require(
                isinstance(raw_opts, list) and len(raw_opts) <= 6,
                f"questions[{idx}].options must be a list of at most 6 items",
            )
            norm_opts: list[Any] = []
            for o_idx, opt in enumerate(raw_opts):
                if isinstance(opt, str):
                    norm_opts.append(check_text(opt.strip(), f"questions[{idx}].options[{o_idx}]", max_len=240))
                elif isinstance(opt, dict):
                    lbl = check_text(
                        str(opt.get("label") or opt.get("id") or "").strip(),
                        f"questions[{idx}].options[{o_idx}].label",
                        max_len=160,
                    )
                    norm_opt = dict(opt)
                    norm_opt["id"] = str(opt.get("id") or f"{q_id}_opt_{o_idx + 1}").strip()[:64]
                    norm_opt["label"] = lbl
                    if "detail" in opt and opt["detail"] is not None:
                        norm_opt["detail"] = str(opt["detail"]).strip()[:400]
                    if "recommended" in opt:
                        norm_opt["recommended"] = bool(opt["recommended"])
                    if opt.get("action") is not None and str(opt.get("action")).strip():
                        act = normalize_decision_action(opt["action"])
                        require(
                            act in allowed_option_actions,
                            f"questions[{idx}].options[{o_idx}].action {act!r} is not allowed here",
                        )
                        norm_opt["action"] = act
                    norm_opts.append(norm_opt)
                else:
                    raise ValidationError(f"questions[{idx}].options[{o_idx}] must be a string or object")
            norm_q["options"] = norm_opts
        out.append(norm_q)
    return out


def get_effective_block_kind(ctx: Mapping[str, Any] | None) -> str:
    """Return effective `block_kind` (`external_wait` or `parked`), defaulting safely for legacy rows."""
    if not isinstance(ctx, Mapping):
        return DEFAULT_BLOCK_KIND
    raw = str(ctx.get("block_kind") or "").strip().lower()
    if raw in BLOCK_KIND_SET:
        return raw
    return DEFAULT_BLOCK_KIND


def get_blocked_since(task_or_dict: Any) -> float | None:
    """Return stable onset timestamp when a task entered `blocked` (never reset by spec/note edits)."""
    if isinstance(task_or_dict, Mapping):
        state = str(task_or_dict.get("state") or "")
        ctx = task_or_dict.get("context")
        updated_at = task_or_dict.get("updated_at")
    else:
        state = str(getattr(task_or_dict, "state", "") or "")
        ctx = getattr(task_or_dict, "context", None)
        updated_at = getattr(task_or_dict, "updated_at", None)
    if state != "blocked":
        return None
    if isinstance(ctx, Mapping):
        raw = ctx.get("blocked_since")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            val = float(raw)
            if math.isfinite(val) and val > 0:
                return val
    if isinstance(updated_at, (int, float)) and not isinstance(updated_at, bool):
        val = float(updated_at)
        if math.isfinite(val) and val > 0:
            return val
    return None


def get_escalation_kind(
    ctx: Mapping[str, Any] | None,
    *,
    escalation_reason: str | None = None,
) -> str:
    """Infer canonical `escalation_kind` cleanly for both new and legacy escalated rows."""
    if isinstance(ctx, Mapping):
        if isinstance(ctx.get("human_signoff_pending"), Mapping):
            return "human_signoff"
        if isinstance(ctx.get("rework_arbitration_meta"), Mapping):
            return "rework_arbitration"
        raw = str(ctx.get("escalation_kind") or "").strip().lower()
        if raw in ESCALATION_KIND_SET:
            return raw
    reason = str(escalation_reason or "").strip().lower()
    if "retry" in reason or "retries" in reason or "exhausted" in reason:
        return "retry_exhausted"
    return DEFAULT_ESCALATION_KIND


def _clean_source_field(raw: Any, name: str, *, max_len: int, strict: bool) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        if strict:
            raise ValidationError(f"{name} must be a string")
        return None
    val = raw.strip()
    if not val:
        return None
    if len(val) > max_len or not val.isprintable():
        if strict:
            raise ValidationError(f"{name} must be printable text <= {max_len} characters")
        val = "".join(ch for ch in val if ch.isprintable()).strip()[:max_len]
        return val or None
    return val


def normalize_escalation_source(
    raw: Mapping[str, Any] | None,
    *,
    default_source_kind: str = "api",
    default_actor: str | None = None,
    escalated_at: float | None = None,
    strict: bool = True,
) -> dict[str, Any]:
    """Validate and normalize structured `escalation_meta` describing who raised an escalation."""
    if raw is not None and not isinstance(raw, Mapping):
        if strict:
            raise ValidationError("escalation_meta must be an object")
        raw = None
    data = dict(raw) if isinstance(raw, Mapping) else {}
    raw_kind = data.get("source_kind")
    if raw_kind is None or (isinstance(raw_kind, str) and not raw_kind.strip()):
        source_kind = default_source_kind
    elif isinstance(raw_kind, str):
        source_kind = raw_kind.strip().lower()
    else:
        if strict:
            raise ValidationError("escalation_meta.source_kind must be a string")
        source_kind = default_source_kind
    if source_kind not in ESCALATION_SOURCE_KIND_SET:
        if strict:
            raise ValidationError(
                f"invalid escalation source_kind {raw_kind!r}; "
                f"choose one of: {', '.join(ESCALATION_SOURCE_KINDS)}"
            )
        source_kind = default_source_kind

    out: dict[str, Any] = {"source_kind": source_kind}
    actor = _clean_source_field(
        data.get("actor") if data.get("actor") is not None else default_actor,
        "escalation_meta.actor",
        max_len=120,
        strict=strict,
    )
    if actor:
        out["actor"] = actor
    for key, max_len in (
        ("harness", 64),
        ("session_id", 128),
        ("session_label", 120),
        ("profile_id", 120),
        ("run_id", 120),
        ("rule", 120),
        ("finding_id", 120),
    ):
        cleaned = _clean_source_field(data.get(key), f"escalation_meta.{key}", max_len=max_len, strict=strict)
        if cleaned:
            out[key] = cleaned

    raw_reviewers = data.get("reviewers")
    if raw_reviewers is not None:
        if isinstance(raw_reviewers, (list, tuple)):
            revs: list[str] = []
            for item in raw_reviewers[:6]:
                raw_item = (
                    item.get("id") or item.get("profile_id") or item.get("name")
                    if isinstance(item, Mapping)
                    else item
                )
                c_rev = _clean_source_field(raw_item, "escalation_meta.reviewers", max_len=120, strict=strict)
                if c_rev and c_rev not in revs:
                    revs.append(c_rev)
            if revs:
                out["reviewers"] = revs
        elif strict:
            raise ValidationError("escalation_meta.reviewers must be a list of strings")

    raw_at = data.get("escalated_at") if data.get("escalated_at") is not None else escalated_at
    if isinstance(raw_at, (int, float)) and not isinstance(raw_at, bool):
        fval = float(raw_at)
        if math.isfinite(fval) and fval > 0:
            out["escalated_at"] = fval
    elif raw_at is not None and strict:
        raise ValidationError("escalation_meta.escalated_at must be a positive finite number")

    return out


def get_escalation_source(
    ctx: Mapping[str, Any] | None,
    *,
    escalation_reason: str | None = None,
) -> dict[str, Any] | None:
    """Return normalized escalation provenance for current or legacy escalated rows.

    Never guesses a session from stale `last_owner_thread` when explicit provenance is absent.
    """
    if isinstance(ctx, Mapping):
        raw_meta = ctx.get("escalation_meta")
        if isinstance(raw_meta, Mapping) and any(
            raw_meta.get(k) for k in ("source_kind", "session_id", "harness", "actor", "profile_id")
        ):
            default_sk = "session" if (raw_meta.get("session_id") or raw_meta.get("harness")) else "api"
            return normalize_escalation_source(raw_meta, default_source_kind=default_sk, strict=False)

        signoff = ctx.get("human_signoff_pending")
        if isinstance(signoff, Mapping):
            return normalize_escalation_source(
                {"source_kind": "acceptance", "reviewers": signoff.get("reviewers")},
                default_source_kind="acceptance",
                strict=False,
            )

        if isinstance(ctx.get("rework_arbitration_meta"), Mapping):
            last_acc = ctx.get("last_acceptance_review")
            revs = last_acc.get("reviewers") if isinstance(last_acc, Mapping) else None
            return normalize_escalation_source(
                {"source_kind": "acceptance", "reviewers": revs},
                default_source_kind="acceptance",
                strict=False,
            )

        rev_fb = ctx.get("review_feedback")
        if isinstance(rev_fb, Mapping) and str(rev_fb.get("verdict") or "").strip().lower() == "needs_human":
            return normalize_escalation_source(
                {"source_kind": "acceptance", "reviewers": rev_fb.get("reviewers")},
                default_source_kind="acceptance",
                strict=False,
            )

    if get_escalation_kind(ctx, escalation_reason=escalation_reason) == "retry_exhausted":
        return {"source_kind": "system"}
    return None


def format_escalation_source_text(source: Mapping[str, Any] | None) -> str:
    """Format a concise plain-text Chinese provenance summary for notifications, logs, and tooltips."""
    if not isinstance(source, Mapping):
        return ""
    kind = str(source.get("source_kind") or "").strip().lower()
    harness_raw = str(source.get("harness") or "").strip()
    harness = _ESCALATION_HARNESS_LABELS.get(harness_raw.casefold(), harness_raw) if harness_raw else ""
    sid = str(source.get("session_id") or "").strip()
    slabel = str(source.get("session_label") or "").strip()
    actor = str(source.get("actor") or "").strip()

    if kind == "session":
        head = f"{harness} 会话" if harness else "会话"
        parts = [head]
        if slabel:
            parts.append(slabel)
        if sid:
            parts.append(sid)
        elif not slabel:
            parts.append("（未提供会话 ID）")
        return " ".join(parts)
    if kind == "acceptance":
        revs = [str(r).strip() for r in (source.get("reviewers") or ()) if str(r).strip()]
        run_id = str(source.get("run_id") or "").strip()
        detail = ", ".join(revs[:3]) if revs else run_id
        return f"独立验收（{detail}）" if detail else "独立验收"
    if kind == "ui":
        return f"Web 看板手动升级（{actor}）" if actor else "Web 看板手动升级"
    if kind == "system":
        if sid:
            sess = f"{harness} · {sid}" if harness else sid
            return f"系统自动升级（关联会话：{sess}）"
        return "系统自动升级"
    if kind == "api":
        if actor:
            return f"CLI / API（{actor}，未附带会话 ID）"
        return "CLI / API（未附带会话 ID）"
    return actor or sid or harness


def allowed_ui_actions_for_state(
    state: str,
    *,
    has_signoff_pending: bool = False,
    is_infra_retryable: bool = False,
) -> tuple[str, ...]:
    """Return canonical UI action identifiers permitted for a task in `state`."""
    if state in TERMINAL_TASK_STATES:
        return ("reopen",)
    actions: list[str] = []
    if state == "ready":
        actions.append("claim")
    if state == "blocked":
        actions.append("unblock")
    if state in ("pending", "ready", "claimed"):
        actions.append("block")
    if state != "escalated":
        actions.append("escalate")
    if state in ("claimed", "verifying", "awaiting_acceptance"):
        actions.append("requeue")
        if state == "awaiting_acceptance" and is_infra_retryable:
            actions.append("force_rework")
    if state != "escalated" or not has_signoff_pending:
        actions.append("complete")
    actions.extend(("edit", "cancel"))
    return tuple(actions)


def _task_field(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, Mapping):
        return item.get(key, default)
    return getattr(item, key, default)


class GoalBlockedSummary(TypedDict):
    heads: list[dict[str, Any]]
    unique_downstream_count: int
    unique_goal_count: int


def compute_goal_blocked_heads(
    tasks: Iterable[Any],
    *,
    now: float | None = None,
    goal_task_ids: set[str] | frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    """Return the ranked chain heads with bounded per-head ID samples."""
    return compute_goal_blocked_summary(tasks, now=now, goal_task_ids=goal_task_ids)["heads"]


def is_active_external_blocker(t: Any, *, now: float) -> bool:
    if t is None or str(_task_field(t, "state", "")) != "blocked":
        return False
    ctx = _task_field(t, "context", None)
    if isinstance(ctx, Mapping) and ctx.get("consolidated_into"):
        return False
    reason = str(_task_field(t, "blocked_reason", "") or "").strip()
    if reason.startswith("consolidated_into:"):
        return False
    if get_effective_block_kind(ctx) == "parked":
        return False
    defer = _task_field(t, "defer_until", None)
    if isinstance(defer, (int, float)) and not isinstance(defer, bool) and float(defer) > now:
        return False
    return True


def compute_goal_blocked_summary(
    tasks: Iterable[Any],
    *,
    now: float | None = None,
    goal_task_ids: set[str] | frozenset[str] | None = None,
) -> GoalBlockedSummary:
    """Identify minimal root-cause active external blockers impeding open goal-track work.

    Excludes:
    - `block_kind == "parked"` (explicit long-term deferred items)
    - Future `defer_until > now` (scheduled wait not yet due)
    - Internal consolidation children (`consolidated_into`)

    When `A` is blocked and `B` depends on `A` (even if `B` is also blocked), only root cause
    `A` is emitted as a chain head, together with its full open downstream impact set.
    """
    ts_now = time.time() if now is None else float(now)
    task_list = list(tasks)
    by_id: dict[str, Any] = {}
    children_by_parent: dict[str, list[str]] = {}
    open_ids: set[str] = set()
    explicit_goal_ids: set[str] = set(goal_task_ids or ())

    for t in task_list:
        tid = str(_task_field(t, "task_id", "") or "").strip()
        if not tid:
            continue
        by_id[tid] = t
        st = str(_task_field(t, "state", "") or "")
        if st not in TERMINAL_TASK_STATES:
            open_ids.add(tid)
        ctx = _task_field(t, "context", None)
        if goal_task_ids is None and isinstance(ctx, Mapping):
            ga = ctx.get("goal_alignment")
            if isinstance(ga, Mapping) and str(ga.get("track") or "").strip().lower() == "goal":
                explicit_goal_ids.add(tid)

    for tid in open_ids:
        t = by_id[tid]
        for dep in _task_field(t, "depends_on", ()) or ():
            dep_id = str(dep or "").strip()
            if dep_id and dep_id in open_ids:
                children_by_parent.setdefault(dep_id, []).append(tid)

    active_blocked_ids = {tid for tid in open_ids if is_active_external_blocker(by_id[tid], now=ts_now)}

    def _downstream_open(start_tid: str) -> set[str]:
        seen: set[str] = set()
        q: deque[str] = deque(children_by_parent.get(start_tid, ()))
        while q:
            cur = q.popleft()
            if cur in seen or cur == start_tid:
                continue
            seen.add(cur)
            for nxt in children_by_parent.get(cur, ()):
                if nxt not in seen:
                    q.append(nxt)
        return seen

    def _has_active_blocked_ancestor(start_tid: str) -> bool:
        visited: set[str] = set()
        q: deque[str] = deque(str(d).strip() for d in (_task_field(by_id[start_tid], "depends_on", ()) or ()) if str(d).strip())
        while q:
            dep = q.popleft()
            if dep in visited or dep == start_tid:
                continue
            visited.add(dep)
            if dep in active_blocked_ids:
                return True
            dep_task = by_id.get(dep)
            if dep_task is not None and dep in open_ids:
                for p in _task_field(dep_task, "depends_on", ()) or ():
                    pid_s = str(p or "").strip()
                    if pid_s and pid_s not in visited:
                        q.append(pid_s)
        return False

    heads: list[dict[str, Any]] = []
    all_downstream: set[str] = set()
    all_affected_goals: set[str] = set()
    for tid in active_blocked_ids:
        downstream = _downstream_open(tid)
        affected_goals = sorted(
            ({tid} if tid in explicit_goal_ids else set()) | (downstream & explicit_goal_ids)
        )
        if not affected_goals:
            continue
        if _has_active_blocked_ancestor(tid):
            continue
        all_downstream.update(downstream)
        all_affected_goals.update(affected_goals)
        t = by_id[tid]
        ctx = _task_field(t, "context", None)
        since = get_blocked_since(t)
        duration = round(max(0.0, ts_now - since), 1) if since is not None else 0.0
        reason = str(_task_field(t, "blocked_reason", "") or "").strip()
        heads.append(
            {
                "task_id": tid,
                "title": str(_task_field(t, "title", "") or ""),
                "priority": int(_task_field(t, "priority", 100) or 100),
                "block_kind": get_effective_block_kind(ctx),
                "blocked_reason": reason[:240],
                "blocked_since": since,
                "blocked_duration_seconds": duration,
                "downstream_count": len(downstream),
                "downstream_task_ids": sorted(downstream)[:20],
                "affected_goal_count": len(affected_goals),
                "affected_goal_task_ids": affected_goals[:10],
            }
        )

    heads.sort(
        key=lambda item: (
            -item["affected_goal_count"],
            -item["downstream_count"],
            item["priority"],
            -(item["blocked_duration_seconds"]),
            item["task_id"],
        )
    )
    return {
        "heads": heads,
        "unique_downstream_count": len(all_downstream),
        "unique_goal_count": len(all_affected_goals),
    }
