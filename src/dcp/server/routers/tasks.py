"""TaskBoard CRUD, lifecycle, GitHub sync, audit, guide, and progress router mixin."""

from __future__ import annotations
from dcp.server.services import rework_metrics, task_decisions, task_dependencies, task_workflow
from dcp.server.services.task_workflow import _TransactionDB

from contextlib import contextmanager
from dataclasses import replace
import json
import logging
import shlex
import math
import re
import time
from collections.abc import Callable
from typing import Any

from ...core.review_policy import resolve_pre_land, review_post_land_cfg
from ...core import (
    ConflictError,
    NotFoundError,
    TaskBoard,
    TaskSpec,
    UnavailableError,
    ValidationError,
)
from ...core.schema import check_positive_int, check_text
from ...core.tasks import (
    DEFAULT_BLOCK_KIND,
    GITHUB_SYNCED_TASK_FIELDS,
    TASK_STATES,
    OPERATOR_PRIVILEGED_DECISION_ACTIONS,
    SAFE_ESCALATION_OPTION_ACTIONS,
    _UNSET,
    acceptance_contract_sha256,
    build_spec_status,
    normalize_block_kind,
    normalize_decision_questions,
    normalize_escalation_kind,
    sanitize_public_task_context,
    normalize_acceptance_items,
    normalize_dependency_links,
    normalize_depends_on,
    normalize_owned_paths,
    normalize_standalone_reason,
    normalize_task_labels,
    parse_semantic_local_task_id,
    resolve_prefix_for_labels,
    validate_max_auto_retries,
    validate_priority,
)
from ...core.tasks.author_packet import author_read_status, lean_author_packet
from ...core.tasks.fsm import completion_review_scope
from ...core.tasks.models import spec_thin_warning
from ...pipeline import (
    TASK_TRACK_CHOICES,
    TASK_TRACK_LABELS,
    award_catalog_nodes_commit,
    build_github_drift_warning,
    catalog_bound_task_ids,
    compute_goal_alignment,
    compute_overall_progress,
    create_github_issue_for_task,
    has_explicit_task_track,
    has_gate_scope_label,
    has_non_gate_label,
    is_task_orphaned_gate,
    linked_issue_number,
    load_project_goal_catalog,
    reconcile_goal_alignment,
    resolve_goal_catalog_track_policy,
    sync_issues_to_board,
    sync_task_completion_best_effort,
    sync_task_update_to_github,
)
from .compound import attach_author_compound_lessons, list_audit_page
from ...core.errors import DetailedConflictError
from .guide_builder import build_guide
from .path_observations import handle_path_observations, with_observation_offer
from ...pipeline.goal_catalog import (
    CatalogSnapshot,
    catalog_snapshots,
    catalog_write,
    resolve_task_track_label,
)
from ...pipeline.goal_orchestration import query_goal_orchestration
from ...pipeline.issue_sync import resolve_github_sync_policy
from ...pipeline.milestone_views import (
    build_dependency_graph,
    compute_milestone_views,
    evaluate_task_acceptance_rule,
    has_acceptance_rules,
    parse_acceptance_rules,
    parse_milestone_views,
    selection_scope,
)
from ...pipeline.review_policy import (
    check_exempt_label_paths_warning,
    estimate_task_review_profile,
    exempt_label_set,
    has_review_routing_policy,
    pre_land_config,
)
from .base import HttpResponse
from .policy_explain import explain_policy, preview_task_checks, task_land_checklist


def validate_goal_catalog_task_labels_for_spec(
    spec: Any,
    *,
    task_id: str = "",
    labels: tuple[str, ...] = (),
    source: str = "",
    bound_hint: bool = False,
    check_category: bool = True,
) -> list[str]:
    """Shared task track & category label validator against project `goal_catalog` policy."""
    policy = resolve_goal_catalog_track_policy(spec.config)
    if not policy["enabled"]:
        return []
    pid = spec.project_id
    raw_rules = spec.config.get("task_display_prefixes")
    prefix_rules = [r for r in raw_rules if isinstance(r, dict)] if isinstance(raw_rules, list) else []
    valid_cats = [
        str(rule.get("label") or "").strip()
        for rule in prefix_rules
        if resolve_prefix_for_labels([rule.get("label")], prefix_rules)
    ]
    category_flag = f" --label {shlex.quote(valid_cats[0])}" if valid_cats else ""
    norm_labels = normalize_task_labels(labels)
    labels_cf = {lbl.casefold() for lbl in norm_labels}

    if check_category and policy["require_category_label"] and valid_cats and not task_id:
        valid_cats_cf = {c.casefold() for c in valid_cats}
        if not (labels_cf & valid_cats_cf):
            raise ValidationError(
                f"Project '{pid}' requires a category label on task creation for ID prefix assignment. "
                f"Pass --label <category> using one of: {', '.join(valid_cats)}."
            )

    is_bound = bound_hint
    if not is_bound and task_id:
        catalog = load_project_goal_catalog(spec)
        is_bound = task_id in catalog_bound_task_ids(catalog)

    gate_scopes = policy["gate_scope_labels"]
    gate_track_label = policy["gate_track_label"]
    non_gate = policy["non_gate_labels"]
    warnings: list[str] = []
    has_track = has_explicit_task_track(
        norm_labels,
        source=source,
        gate_scope_labels=gate_scopes,
        non_gate_labels=non_gate,
    )
    if not is_bound and not has_track:
        extra_parts: list[str] = []
        if non_gate:
            extra_parts.append(f"non_gate_labels={', '.join(non_gate)}")
        if gate_scopes:
            extra_parts.append(f"gate_scope_labels={', '.join(gate_scopes)}")
        extra_hint = f" (project custom labels: {'; '.join(extra_parts)})" if extra_parts else ""
        if policy["require_track_label"]:
            raise ValidationError(
                f"Project '{pid}' requires an explicit task track for its goal catalog. "
                f"Pass --track <{'|'.join(TASK_TRACK_CHOICES)}> "
                f"(bug=non-gate defect fix, roadmap=non-gate improvement, chore=maintenance, "
                f"post-gate=excluded follow-up, gate={gate_track_label} gate blocker){extra_hint}. "
                f'Example: dcp task add --project {pid} --title "<title>"{category_flag} --track bug --priority 30'
            )
        warnings.append(
            f"No task track specified for goal-catalog project '{pid}'. "
            f"Pass --track <{'|'.join(TASK_TRACK_CHOICES)}> (or an equivalent track label) "
            f"so this task is categorized accurately on the scorecard."
        )
    elif not is_bound and has_gate_scope_label(norm_labels, gate_scope_labels=gate_scopes):
        matched_gate = [lbl for lbl in norm_labels if has_gate_scope_label((lbl,), gate_scope_labels=gate_scopes)]
        warnings.append(
            f"Task is marked as a catalog gate task ({', '.join(matched_gate)}) and is not yet bound to any "
            f"goal_catalog node; bind it in the catalog or add it to a bound gate task's depends_on."
        )
    return warnings


class TasksRouterMixin:
    """Handlers for TaskBoard CRUD, lifecycle transitions, GitHub sync, audit, guide, and progress."""

    db: Any
    github: Any
    projects: Any
    tasks: Any
    _metrics_lock: Any
    _github_sync_status: dict[str, dict[str, Any]]
    _handle_path_observations = handle_path_observations

    _TASK_CONTENT_FIELDS = frozenset({
        "title", "priority", "depends_on", "dependency_links", "standalone_reason",
        "owned_paths", "acceptance", "exploratory_acceptance", "max_auto_retries", "description", "labels",
    })
    _ALLOWED_TASK_ADD_KEYS = _TASK_CONTENT_FIELDS | {
        "task_id", "track", "context", "blocked_reason", "block_kind", "defer_until", "defer_seconds", "sync_github",
    }
    _CONTENT_TASK_UPDATE_KEYS = _TASK_CONTENT_FIELDS | {"track", "add_labels", "remove_labels"}
    _ALLOWED_TASK_UPDATE_KEYS = _CONTENT_TASK_UPDATE_KEYS | {
        "expected_description_cas_sha256", "reason", "sync_github", "allow_orphan_gate", "dependency_wait",
    }

    def _handle_project_guide(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        scope = "projects:read" if "files" in query else "tasks:read"
        self._authenticate(headers, scope, pid)
        proj = self.projects.get(pid)
        spec = proj.spec
        if "files" in query:
            return HttpResponse(200, explain_policy(spec, self.plugins.get(spec.adapter), query))
        return HttpResponse(200, build_guide(spec, self._project_prefix_rules(pid), self.plugins.get(spec.adapter).review,
                                             compact=query.get("compact") == "true"))

    _parse_strict_bool = staticmethod(task_workflow.parse_strict_bool)

    @staticmethod
    def _build_public_task_spec(
        body: dict[str, Any],
        *,
        project_config: dict[str, Any] | None = None,
    ) -> TaskSpec:
        unknown = sorted(body.keys() - TasksRouterMixin._ALLOWED_TASK_ADD_KEYS)
        if unknown:
            raise ValidationError(f"unexpected task add fields: {unknown}")
        raw_tid = body.get("task_id")
        if raw_tid is None:
            task_id = ""
        elif isinstance(raw_tid, str):
            task_id = raw_tid.strip()
        else:
            raise ValidationError("task_id must be a string when provided")
        if task_id and re.fullmatch(r"gh-\d+", task_id, re.IGNORECASE):
            raise ValidationError("task_id prefix 'gh-<N>' is reserved for synced GitHub issues")
        if "title" not in body or not isinstance(body["title"], str):
            raise ValidationError("title is required and must be a string")
        raw_desc = body.get("description", "")
        if raw_desc is None:
            raw_desc = ""
        if not isinstance(raw_desc, str):
            raise ValidationError("description must be a string")
        raw_labels = body.get("labels", ())
        if raw_labels is None:
            raw_labels = ()
        if not isinstance(raw_labels, (list, tuple)):
            raise ValidationError("labels must be a list of strings")
        merged_labels = list(raw_labels)
        if "track" in body and body["track"] is not None:
            if not isinstance(body["track"], str):
                raise ValidationError(f"track must be one of: {', '.join(TASK_TRACK_CHOICES)}")
            track_key = body["track"].strip().lower()
            track_lbl = resolve_task_track_label(track_key, project_config)
            if track_lbl is None:
                raise ValidationError(f"invalid track {body['track']!r}; choose one of: {', '.join(TASK_TRACK_CHOICES)}")
            if track_lbl.casefold() not in {str(x).strip().casefold() for x in merged_labels if isinstance(x, str)}:
                merged_labels.append(track_lbl)
        safe_ctx = sanitize_public_task_context(body.get("context"))
        if "pre_land_waiver" in safe_ctx:
            raise ValidationError("context contains server-managed reserved key: pre_land_waiver")
        if "worklog" in safe_ctx:
            raise ValidationError("context contains server-managed reserved key: worklog")
        raw_exp_ac = body.get("exploratory_acceptance", ())
        if raw_exp_ac is None:
            raw_exp_ac = ()
        return TaskSpec(
            task_id=task_id,
            title=body["title"].strip(),
            priority=validate_priority(body.get("priority", 100)),
            depends_on=normalize_depends_on(body.get("depends_on", ())),
            owned_paths=normalize_owned_paths(body.get("owned_paths", ())),
            acceptance=normalize_acceptance_items(body.get("acceptance", ())),
            exploratory_acceptance=normalize_acceptance_items(raw_exp_ac, field_name="exploratory_acceptance"),
            dependency_links=normalize_dependency_links(body.get("dependency_links")),
            standalone_reason=normalize_standalone_reason(body.get("standalone_reason")),
            context=safe_ctx,
            max_auto_retries=validate_max_auto_retries(body.get("max_auto_retries", 3)),
            description=raw_desc,
            labels=tuple(merged_labels),
        )

    def _validate_goal_catalog_task_labels(
        self,
        proj: Any,
        *,
        task_id: str,
        labels: tuple[str, ...],
        source: str = "",
        bound_hint: bool = False,
        check_category: bool = True,
    ) -> list[str]:
        """Validate/advise task track & category labels against project `goal_catalog` policy."""
        return validate_goal_catalog_task_labels_for_spec(
            proj.spec,
            task_id=task_id,
            labels=labels,
            source=source,
            bound_hint=bound_hint,
            check_category=check_category,
        )

    _refresh_goal_alignment_best_effort = task_workflow.refresh_goal_alignment_best_effort
    _project_prefix_rules = task_workflow.project_prefix_rules

    def _add_task_impl(self, pid: str, body: dict[str, Any], *, actor: str) -> HttpResponse:
        proj = self.projects.get(pid)
        spec = self._build_public_task_spec(body, project_config=proj.spec.config)

        raw_blocked = body.get("blocked_reason")
        blocked_reason: str | None = None
        if raw_blocked is not None:
            if not isinstance(raw_blocked, str):
                raise ValidationError("blocked_reason must be a string")
            cleaned_blk = raw_blocked.strip()
            if not cleaned_blk:
                raise ValidationError("blocked_reason must be non-empty when provided")
            blocked_reason = check_text(cleaned_blk, "blocked_reason", max_len=500)

        defer_until: float | None = None
        if body.get("defer_until") is not None:
            if isinstance(body["defer_until"], bool):
                raise ValidationError("defer_until must be a number")
            defer_until = float(body["defer_until"])
            if not math.isfinite(defer_until):
                raise ValidationError("defer_until must be finite")
        elif body.get("defer_seconds") is not None:
            if isinstance(body["defer_seconds"], bool):
                raise ValidationError("defer_seconds must be a positive number")
            defer_sec = float(body["defer_seconds"])
            if not math.isfinite(defer_sec) or defer_sec <= 0:
                raise ValidationError("defer_seconds must be > 0")
            defer_until = time.time() + defer_sec

        if defer_until is not None and not blocked_reason:
            raise ValidationError("defer_seconds/defer_until requires blocked_reason")
        raw_block_kind = body.get("block_kind")
        if raw_block_kind is not None and not blocked_reason:
            raise ValidationError("block_kind requires blocked_reason")
        block_kind = (
            normalize_block_kind(raw_block_kind, default=DEFAULT_BLOCK_KIND)
            if blocked_reason is not None
            else None
        )

        want_sync_gh = self._parse_strict_bool(body, "sync_github", False)

        pre_cfg = pre_land_config(proj.spec)
        track_warnings = self._validate_goal_catalog_task_labels(
            proj,
            task_id=spec.task_id,
            labels=spec.labels,
            source=str(spec.context.get("source") or ""),
            bound_hint=False,
            check_category=True,
        )
        if want_sync_gh and resolve_github_sync_policy(proj.spec)["enabled"]:
            spec = replace(spec, context={**spec.context, "local_edit_drift": {
                "pending_issue_create": True, "create_unattempted": True, "first_create_attempt_at": time.time(),
                "last_error_at": time.time(), "fields": [], "field_revisions": {},
            }})
        prefix_rules = self._project_prefix_rules(pid)
        rec = self.tasks.add_task(
            pid,
            spec,
            prefix_rules=prefix_rules,
            actor=actor,
            blocked_reason=blocked_reason,
            block_kind=block_kind,
            defer_until=defer_until,
        )

        warnings = self._dependency_warnings(pid, rec.depends_on)
        warnings.extend(track_warnings)
        if has_review_routing_policy(pre_cfg):
            routing_warning = check_exempt_label_paths_warning(pre_cfg, rec.owned_paths, rec.context.get("labels") or ())
            if routing_warning:
                warnings.append(routing_warning)
        gh_sync: dict[str, Any] | None = None
        if want_sync_gh and not resolve_github_sync_policy(proj.spec)["enabled"]:
            gh_sync = {"synced": False, "reason": "non_github_provider" if proj.spec.provider != "github" else "github_sync_disabled"}
            warnings.append(f"Skipped GitHub Issue creation for {pid}: {gh_sync['reason']}")
        elif want_sync_gh:
            gh_res = create_github_issue_for_task(
                self.projects,
                self.tasks,
                self.github,
                pid,
                rec.task_id,
                actor=actor,
            )
            gh_warnings = [str(w) for w in (gh_res.get("warnings") or ()) if str(w).strip()]
            warnings.extend(gh_warnings)
            gh_sync = {k: v for k, v in gh_res.items() if k != "warnings"}
        self._refresh_goal_alignment_best_effort(pid)
        rec = self.tasks.get(pid, rec.task_id)
        self._record_patrol_event(pid, reason="task_added")
        thin_warning = spec_thin_warning(rec)
        advisory = {"spec_thin_warning": thin_warning} if thin_warning else {}

        return HttpResponse(
            201,
            {
                "task": rec.to_dict(),
                "github_sync": gh_sync,
                "warnings": warnings,
                **advisory,
            },
        )

    def _handle_add_task(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        principal = self._authenticate(headers, "tasks:write", pid)  # type: ignore[attr-defined]
        return self._add_task_impl(pid, self._parse_json(raw_body), actor=principal.name)  # type: ignore[attr-defined]


    @contextmanager
    def _task_label_write(self, pid, tid, requested_labels, require_operator):
        # Check under TaskBoard's write lock so a concurrent rejection cannot race the edit.
        with self.db.write() as conn:
            spec = self.projects.get(pid, conn=conn).spec
            policy = pre_land_config(spec)
            protected_labels = exempt_label_set(policy)
            for rule in policy.get("profile_routing_rules", ()):
                if rule["profile"] != "code_strict":
                    protected_labels.update(label.casefold() for label in rule.get("match_labels", ()))
            if has_acceptance_rules(spec.config):
                protected_labels.update(label.casefold() for label in parse_acceptance_rules(spec.config).exempt_labels)
            requested = protected_labels.intersection(label.casefold() for label in requested_labels)
            if requested:
                ctx = self.tasks.get(pid, tid, conn=conn).context
                existing = {label.casefold() for label in ctx.get("labels") or ()}
                if requested - existing and (
                    int(ctx.get("review_reject_count") or 0) > 0
                    or (ctx.get("review_feedback") or {}).get("verdict") == "reject"
                    or ctx.get("locked_rework_findings")
                ):
                    require_operator()
            yield conn

    def _handle_consolidate_tasks(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        principal = self._authenticate(headers, "tasks:write", pid)
        body = self._parse_json(raw_body)
        dry_run = self._parse_strict_bool(body, "dry_run", False)
        task_ids = body.get("task_ids")
        if task_ids is not None and (
            not isinstance(task_ids, list) or any(not isinstance(t, str) or not t.strip() for t in task_ids)
        ):
            raise ValidationError("task_ids must be an array of task IDs")
        limits = {
            name: check_positive_int(body.get(name, default), name)
            for name, default in (("max_domains", 2), ("max_items", 12), ("min_group_size", 2))
        }
        if "max_paths" in body:
            limits["max_paths"] = check_positive_int(body["max_paths"], "max_paths")
        proj = self.projects.get(pid)
        catalog = load_project_goal_catalog(proj.spec)
        records = self.tasks.list_tasks(pid)
        gate_ids = catalog_bound_task_ids(catalog)
        for task in records:
            issue = linked_issue_number(task)
            if issue is not None and f"gh-{issue}" in gate_ids:
                gate_ids.add(task.task_id)
        for view in parse_milestone_views(proj.spec.config):
            gate_ids.update(view.anchor_tasks)
        deps = build_dependency_graph(records)["depends_on"]
        pending = list(gate_ids)
        while pending:
            for dep in deps.get(pending.pop(), ()):
                if dep not in gate_ids:
                    gate_ids.add(dep)
                    pending.append(dep)
        result = self.tasks.consolidate_tasks(
            pid, task_ids=task_ids, gate_task_ids=gate_ids, prefix_rules=self._project_prefix_rules(pid),
            actor=principal.name, dry_run=dry_run, **limits,
        )
        return HttpResponse(200, result)

    def _handle_append_task_note(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        principal = self._authenticate(headers, "tasks:write", pid)
        body = self._parse_json(raw_body)
        note = rework_metrics.append_note(self.tasks, pid, tid, body, principal)
        return HttpResponse(201, {"note": note})

    @staticmethod
    def _parse_csv_query(query: dict[str, str], key: str) -> tuple[str, ...]:
        raw = str(query.get(key) or "").strip()
        if not raw:
            return ()
        return tuple(x.strip() for x in raw.split(",") if x.strip())

    def _handle_list_tasks(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "tasks:read", pid)  # type: ignore[attr-defined]
        if "state" in query and query["state"] not in TASK_STATES:
            raise ValidationError(f"state must be one of {', '.join(TASK_STATES)}; use the rework view for rework")
        match_lbls = self._parse_csv_query(query, "label")
        avoid_lbls = self._parse_csv_query(query, "exclude_label")
        return HttpResponse(
            200,
            {
                "tasks": [
                    t.to_dict()
                    for t in self.tasks.list_tasks(
                        pid,
                        state=query.get("state"),
                        match_labels=match_lbls,
                        avoid_labels=avoid_lbls,
                    )
                ]
            },
        )

    def _handle_next_tasks(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "tasks:read", pid)  # type: ignore[attr-defined]
        with self.db.read() as conn:
            conn.execute("BEGIN")
            spec = self.projects.get(pid, conn=conn).spec
            allowed = None
            if {"milestone", "anchor", "scope_label", "scope_exclude_label"} & query.keys():
                allowed = selection_scope(
                    spec, self.tasks.list_tasks(pid, conn=conn), milestone=query.get("milestone"),
                    anchors=self._parse_csv_query(query, "anchor"),
                    include_labels=self._parse_csv_query(query, "scope_label"),
                    exclude_labels=self._parse_csv_query(query, "scope_exclude_label"),
                )
            policy = review_post_land_cfg(spec.config)
            maximum = query.get("max_awaiting_acceptance", policy.get("max_awaiting_backpressure"))
            try:
                maximum = int(maximum) if maximum is not None else None
                urgent = int(policy.get("urgent_priority_cutoff", 15))
            except (ValueError, TypeError) as exc:
                raise ValidationError("acceptance backpressure settings must be integers") from exc
            selected = self.tasks.next_ready_tasks(
                pid, conn=conn, allowed_task_ids=allowed, limit=int(query.get("limit", "5")),
                env_tag=query.get("env"), exclude_env_tags=self._parse_csv_query(query, "exclude_env"),
                max_awaiting_acceptance=maximum, urgent_priority_cutoff=urgent,
                match_labels=self._parse_csv_query(query, "label"),
                avoid_labels=self._parse_csv_query(query, "exclude_label"),
            )
        return HttpResponse(200, {"tasks": [t.to_dict() for t in selected]})

    def _task_land_checklist(self, task):
        try:
            spec = self.projects.get(task.project_id).spec
            return task_land_checklist(spec, self.plugins.get(spec.adapter), task)
        except Exception as exc:
            # This is an advisory view. Plugins and machine-local harness configuration
            # can be unavailable independently of the stored task.
            return {"available": False, "error": str(exc), "summary": [f"合入检查清单暂不可用：{exc}"]}

    def _handle_get_task(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        self._authenticate(headers, "tasks:read", pid)  # type: ignore[attr-defined]
        rec = self.tasks.get(pid, tid)
        packet = rec.to_dict()
        packet["land_checklist"] = self._task_land_checklist(rec)
        if rec.context.get("consolidated_children"):
            catalog = load_project_goal_catalog(self.projects.get(pid).spec)
            if catalog is not None:
                packet["context"] = {**rec.context, "goal_alignment": self._live_completion_alignment(pid, rec, catalog)}
        desc_info = self.tasks.read_task_text(pid, tid, "description")
        body_info = self.tasks.read_task_text(pid, tid, "issue_body")
        return HttpResponse(
            200,
            {
                "task": packet,
                "acceptance_sha256": acceptance_contract_sha256(rec.acceptance, rec.exploratory_acceptance),
                "description": desc_info["text"],
                "description_status": desc_info["status"],
                "description_cas_sha256": desc_info["cas_sha256"],
                "description_bytes": desc_info["bytes"],
                "issue_body": body_info["text"],
                "issue_body_status": body_info["status"],
                "issue_body_cas_sha256": body_info["cas_sha256"],
                "issue_body_bytes": body_info["bytes"],
            },
        )

    def _update_task_impl(
        self,
        pid: str,
        tid: str,
        body: dict[str, Any],
        *,
        actor: str,
        require_operator: Callable[[], Any] | None = None,
    ) -> HttpResponse:
        unknown_keys = sorted(set(body.keys()) - self._ALLOWED_TASK_UPDATE_KEYS)
        if unknown_keys:
            raise ValidationError(f"unexpected task update fields: {unknown_keys}")

        reason = body.get("reason")
        if reason is not None and not isinstance(reason, str):
            raise ValidationError("reason must be a string")
        want_sync_gh = task_workflow.parse_strict_bool(body, "sync_github", False)
        allow_orphan_gate = task_workflow.parse_strict_bool(body, "allow_orphan_gate", False)

        has_content_fields = any(k in body for k in self._CONTENT_TASK_UPDATE_KEYS)
        proj = self.projects.get(pid)
        cur_before = self.tasks.get(pid, tid)
        issue_num = linked_issue_number(cur_before)

        upd_labels: Any = body["labels"] if "labels" in body else _UNSET
        upd_add_labels: Any = body.get("add_labels", _UNSET)
        upd_remove_labels: Any = body.get("remove_labels", _UNSET)
        if "track" in body:
            if not isinstance(body["track"], str):
                raise ValidationError(f"track must be one of: {', '.join(TASK_TRACK_CHOICES)}")
            track_key = body["track"].strip().lower()
            proj_policy = resolve_goal_catalog_track_policy(proj.spec.config)
            proj_track_labels = proj_policy["track_labels"]
            track_lbl = proj_track_labels.get(track_key)
            if track_lbl is None:
                raise ValidationError(f"invalid track {body['track']!r}; choose one of: {', '.join(TASK_TRACK_CHOICES)}")
            if upd_labels is not _UNSET and (upd_add_labels is not _UNSET or upd_remove_labels is not _UNSET):
                raise ValidationError("cannot combine labels with add_labels or remove_labels")
            if upd_labels is not _UNSET:
                if not isinstance(upd_labels, (list, tuple)):
                    raise ValidationError("labels must be a list of strings")
                merged = list(upd_labels)
                if track_lbl.casefold() not in {str(x).strip().casefold() for x in merged if isinstance(x, str)}:
                    merged.append(track_lbl)
                upd_labels = merged
            else:
                if upd_add_labels is not _UNSET and not isinstance(upd_add_labels, (list, tuple)):
                    raise ValidationError("label changes must be lists of strings")
                if upd_remove_labels is not _UNSET and not isinstance(upd_remove_labels, (list, tuple)):
                    raise ValidationError("label changes must be lists of strings")
                cur_adds = list(upd_add_labels) if upd_add_labels is not _UNSET else []
                cur_adds_cf = {str(x).strip().casefold() for x in cur_adds if isinstance(x, str)}
                if track_lbl.casefold() not in cur_adds_cf:
                    cur_adds.append(track_lbl)
                    cur_adds_cf.add(track_lbl.casefold())
                cur_rems = list(upd_remove_labels) if upd_remove_labels is not _UNSET else []
                cur_rems_cf = {str(x).strip().casefold() for x in cur_rems if isinstance(x, str)}
                removable_track_labels = list(
                    dict.fromkeys([
                        *TASK_TRACK_LABELS.values(),
                        *proj_track_labels.values(),
                        *proj_policy["gate_scope_labels"],
                    ])
                )
                for other_lbl in removable_track_labels:
                    if other_lbl.casefold() not in cur_adds_cf and other_lbl.casefold() not in cur_rems_cf:
                        cur_rems.append(other_lbl)
                        cur_rems_cf.add(other_lbl.casefold())
                upd_add_labels = cur_adds
                upd_remove_labels = cur_rems

        if upd_labels is not _UNSET and (upd_add_labels is not _UNSET or upd_remove_labels is not _UNSET):
            raise ValidationError("cannot combine labels with add_labels or remove_labels")

        update_track_warnings: list[str] = []
        touches_labels = (
            upd_labels is not _UNSET
            or upd_add_labels is not _UNSET
            or upd_remove_labels is not _UNSET
        )
        pre_cfg = pre_land_config(proj.spec) if touches_labels or "owned_paths" in body else {}
        if touches_labels and cur_before.state not in ("done", "cancelled", "blocked"):
            cur_existing = normalize_task_labels(cur_before.context.get("labels", ()))
            if upd_labels is not _UNSET:
                if not isinstance(upd_labels, (list, tuple)):
                    raise ValidationError("labels must be a list of strings")
                resulting_labels = normalize_task_labels(upd_labels)
            else:
                if upd_add_labels is not _UNSET and not isinstance(upd_add_labels, (list, tuple)):
                    raise ValidationError("label changes must be lists of strings")
                if upd_remove_labels is not _UNSET and not isinstance(upd_remove_labels, (list, tuple)):
                    raise ValidationError("label changes must be lists of strings")
                add_norm = normalize_task_labels(upd_add_labels) if upd_add_labels is not _UNSET else ()
                rem_norm = set(normalize_task_labels(upd_remove_labels)) if upd_remove_labels is not _UNSET else set()
                resulting_labels = normalize_task_labels(
                    [lbl for lbl in cur_existing if lbl not in rem_norm] + list(add_norm)
                )
            cur_al = cur_before.context.get("goal_alignment")
            bound_hint = isinstance(cur_al, dict) and bool(
                cur_al.get("all_bound_ids")
                or cur_al.get("unaccepted_items")
                or cur_al.get("blocks_goal_tasks")
                or str(cur_al.get("track") or "").strip().lower() in ("goal", "post_gate")
            )
            update_track_warnings = self._validate_goal_catalog_task_labels(
                proj,
                task_id=tid,
                labels=resulting_labels,
                source=str(cur_before.context.get("source") or ""),
                bound_hint=bound_hint,
                check_category=False,
            )

        if "depends_on" in body and not allow_orphan_gate:
            new_deps = normalize_depends_on(body["depends_on"])
            self._check_depends_on_orphan_gates(proj, tid=tid, cur_before=cur_before, new_depends_on=new_deps)

        if "dependency_wait" in body:
            rec, diff, audit_id = task_dependencies.discover_dependencies(self, pid, tid, body, actor=actor)
        elif has_content_fields:
            board = self.tasks
            requested = upd_labels if upd_labels is not _UNSET else upd_add_labels
            if requested is not _UNSET and require_operator is not None:
                labels = normalize_task_labels(requested)
                board = TaskBoard(_TransactionDB(self.db, lambda: self._task_label_write(pid, tid, labels, require_operator)))
            rec, diff, audit_id = board.update_task(
                pid, tid,
                title=body["title"] if "title" in body else _UNSET,
                priority=body["priority"] if "priority" in body else _UNSET,
                depends_on=body["depends_on"] if "depends_on" in body else _UNSET,
                dependency_links=body["dependency_links"] if "dependency_links" in body else _UNSET,
                standalone_reason=body["standalone_reason"] if "standalone_reason" in body else _UNSET,
                owned_paths=body["owned_paths"] if "owned_paths" in body else _UNSET,
                acceptance=body["acceptance"] if "acceptance" in body else _UNSET,
                exploratory_acceptance=body["exploratory_acceptance"] if "exploratory_acceptance" in body else _UNSET,
                max_auto_retries=body["max_auto_retries"] if "max_auto_retries" in body else _UNSET,
                description=body["description"] if "description" in body else _UNSET,
                labels=upd_labels, add_labels=upd_add_labels, remove_labels=upd_remove_labels,
                expected_description_cas_sha256=body["expected_description_cas_sha256"] if "expected_description_cas_sha256" in body else _UNSET,
                track_github_drift_fields=GITHUB_SYNCED_TASK_FIELDS if proj.spec.provider == "github" else None,
                actor=actor, reason=reason,
            )
        elif want_sync_gh:
            if body.get("expected_description_cas_sha256") is not None and not isinstance(
                body["expected_description_cas_sha256"], str
            ):
                raise ValidationError("expected_description_cas_sha256 must be a string or null")
            # Explicit pure writeback of previously accumulated `local_edit_drift` fields.
            rec = cur_before
            diff = {}
            audit_id = None
        else:
            raise ValidationError(
                "at least one updatable field (title, priority, depends_on, owned_paths, acceptance, "
                "exploratory_acceptance, max_auto_retries, description, labels) is required"
            )

        warnings = self._dependency_warnings(pid, rec.depends_on) if "depends_on" in body else []
        warnings.extend(update_track_warnings)
        if has_review_routing_policy(pre_cfg):
            if warning := check_exempt_label_paths_warning(pre_cfg, rec.owned_paths, rec.context.get("labels") or ()):
                warnings.append(warning)
        gh_sync: dict[str, Any] | None = None
        drift_cur = rec.context.get("local_edit_drift")
        if "labels" in diff and parse_semantic_local_task_id(tid):
            categories = {str(rule.get("label", "")).lower() for rule in self._project_prefix_rules(pid)}
            changed = {x.lower() for x in diff["labels"]["before"]} ^ {x.lower() for x in diff["labels"]["after"]}
            if changed & categories:
                warnings.append(f"Category labels changed. Task ID {tid} does not auto-rename.")

        if want_sync_gh:
            if not resolve_github_sync_policy(proj.spec)["enabled"]:
                gh_sync = {"synced": False, "reason": "non_github_provider" if proj.spec.provider != "github" else "github_sync_disabled"}
            elif issue_num is not None:
                try:
                    gh_sync = sync_task_update_to_github(
                        self.projects,
                        self.tasks,
                        self.github,
                        pid,
                        tid,
                        diff=diff,
                        actor=actor,
                        reason=reason.strip() if isinstance(reason, str) and reason.strip() else None,
                    )
                except UnavailableError as exc:
                    gh_sync = {
                        "synced": False,
                        "issue_number": issue_num,
                        "error_kind": getattr(exc, "error_kind", "transient"),
                        "error": str(exc),
                    }
                    warn_diff = diff or {str(f): True for f in ((drift_cur or {}).get("fields") or ())}
                    warn = build_github_drift_warning(rec, warn_diff)
                    if warn:
                        warnings.append(warn)
                    # Atomically record error on active drift object without clobbering concurrent edits.
                    self.tasks.record_github_drift_error(pid, tid, error=str(exc))
            else:
                gh_res = create_github_issue_for_task(
                    self.projects,
                    self.tasks,
                    self.github,
                    pid,
                    tid,
                    actor=actor,
                )
                gh_warnings = [str(w) for w in (gh_res.get("warnings") or ()) if str(w).strip()]
                warnings.extend(gh_warnings)
                gh_sync = {k: v for k, v in gh_res.items() if k != "warnings"}
        elif diff:
            warn = build_github_drift_warning(rec, diff)
            if warn:
                warnings.append(warn)

        if diff.keys() & {"depends_on", "labels"}:
            self._refresh_goal_alignment_best_effort(pid)
        if diff:
            self._record_patrol_event(pid, reason="task_updated")
        rec = self.tasks.get(pid, tid)
        desc_info = self.tasks.read_task_text(pid, tid, "description")

        return HttpResponse(
            200,
            {
                "task": rec.to_dict(),
                "description": desc_info["text"],
                "description_status": desc_info["status"],
                "description_cas_sha256": desc_info["cas_sha256"],
                "changed": bool(diff),
                "diff": diff,
                "audit_id": audit_id,
                "github_sync": gh_sync,
                "warnings": warnings,
            },
        )

    def _handle_update_task(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        principal = self._authenticate(headers, "tasks:write", pid)  # type: ignore[attr-defined]
        return self._update_task_impl(
            pid, tid, self._parse_json(raw_body), actor=principal.name,
            require_operator=lambda: self._authenticate(headers, "projects:write", pid),
        )

    def _handle_list_audit(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "tasks:read", pid)  # type: ignore[attr-defined]
        self.projects.get(pid)
        return HttpResponse(200, list_audit_page(self.db, pid, query))

    def _handle_task_context(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        self._authenticate(headers, "tasks:read", pid)  # type: ignore[attr-defined]
        proj = self.projects.get(pid)
        task_rec = self.tasks.get(pid, tid)
        require_review = completion_review_scope(proj.spec.config) == "all"
        rule_eval: dict[str, Any] | None = None
        if has_acceptance_rules(proj.spec.config):
            rule_eval = evaluate_task_acceptance_rule(proj.spec, task_rec)
            require_review = require_review or bool(rule_eval["requires_acceptance"])
        full = query.get("full", "").lower() in ("1", "true")
        preview = query.get("view") == "candidate"
        author_view = query.get("view") == "author" or full or preview
        ctx = self.tasks.build_task_context(pid, tid, require_review_on_land=require_review, author_view=author_view, full=full)
        read = author_read_status(query, task_rec, ctx)
        present = read is None or read["matched"]
        if author_view and "dependency_resume" in task_rec.context:
            ctx["dependency_resume"] = task_rec.context["dependency_resume"]
        if preview:
            self._authenticate(headers, "projects:read", pid)
            preview_task_checks(proj.spec, self.plugins.get(proj.spec.adapter), task_rec, ctx, query, db=self.db, verifier=self.verifier)
        else:
            attach_author_compound_lessons(ctx, proj.spec, task_rec, author_view=author_view, db=self.db, present=present)
        pre_cfg = resolve_pre_land(proj.spec.config) if ctx["land_checklist"].get("available", True) else {}
        if has_review_routing_policy(pre_cfg):
            ctx["expected_review_profile"] = estimate_task_review_profile(pre_cfg, task_rec)
        if rule_eval is not None:
            ctx["acceptance_rule"] = rule_eval
        if not full and query.get("view") == "author" and query.get("paths") == "lean":
            body = {"context": lean_author_packet(ctx, db=self.db, config=proj.spec.config),
                    **({"author_read": read} if read else {})}
            return with_observation_offer(self, task_rec, body) if present else HttpResponse(200, body)
        return HttpResponse(200, {"context": ctx})

    def _dependency_warnings(self, pid: str, dependencies: tuple[str, ...]) -> list[str]:
        warnings = []
        for dep in dependencies:
            try:
                dependency = self.tasks.get(pid, dep)
            except NotFoundError:
                warnings.append(f"depends_on target does not exist: {dep}")
                continue
            if dependency.state == "cancelled":
                warnings.append(f"dependency '{dep}' is cancelled; task will remain pending until depends_on is updated")
        return warnings

    def _check_depends_on_orphan_gates(
        self,
        proj: Any,
        *,
        tid: str,
        cur_before: Any,
        new_depends_on: tuple[str, ...],
    ) -> None:
        """Block depends_on edge removals that newly detach an active gate-labeled task from Goal Catalog."""
        removed = [d for d in cur_before.depends_on if d not in new_depends_on]
        if not removed:
            return
        catalog = load_project_goal_catalog(proj.spec)
        if catalog is None or not catalog.all_nodes():
            return
        policy = resolve_goal_catalog_track_policy(proj.spec.config)
        pid = proj.spec.project_id
        all_tasks = self.tasks.list_tasks(pid)
        before_al = compute_goal_alignment(catalog, all_tasks)["task_alignment"]
        projected = [replace(t, depends_on=new_depends_on) if t.task_id == tid else t for t in all_tasks]
        after_al = compute_goal_alignment(catalog, projected)["task_alignment"]
        bound_ids = catalog_bound_task_ids(catalog)
        gate_scopes = policy["gate_scope_labels"]
        non_gate = policy["non_gate_labels"]
        newly_orphaned = [
            t.task_id
            for t in all_tasks
            if t.task_id != tid
            and not is_task_orphaned_gate(
                t,
                alignment_entry=before_al.get(t.task_id),
                bound_task_ids=bound_ids,
                gate_scope_labels=gate_scopes,
                non_gate_labels=non_gate,
            )
            and is_task_orphaned_gate(
                t,
                alignment_entry=after_al.get(t.task_id),
                bound_task_ids=bound_ids,
                gate_scope_labels=gate_scopes,
                non_gate_labels=non_gate,
            )
        ]
        if newly_orphaned:
            first = newly_orphaned[0]
            raise DetailedConflictError(
                f"Removing depends_on on {tid} would orphan {', '.join(newly_orphaned)}. "
                "Rebind them, change their track, or explicitly pass --allow-orphan-gate.",
                {"orphaned_task_ids": newly_orphaned, "task_id": first, "candidate_tracks": [track for track in TASK_TRACK_CHOICES if track != "gate"]},
            )

    def _check_claim_orphan_gate(
        self,
        pid: str,
        tid: str,
        *,
        owner_thread: str | None,
    ) -> None:
        """Block fresh claims/takeovers of active gate-labeled tasks detached from Goal Catalog."""
        proj = self.projects.get(pid)
        policy = resolve_goal_catalog_track_policy(proj.spec.config)
        if not policy["enabled"]:
            return
        cur = self.tasks.get(pid, tid)
        if cur.state not in ("ready", "claimed"):
            return
        req_owner = str(owner_thread or "").strip() or None
        if cur.state == "claimed" and req_owner and cur.owner_thread == req_owner:
            return
        labels = cur.context.get("labels") or ()
        if has_non_gate_label(labels, extra_non_gate_labels=policy["non_gate_labels"]):
            return
        if not has_gate_scope_label(labels, gate_scope_labels=policy["gate_scope_labels"]):
            return
        catalog = load_project_goal_catalog(proj.spec)
        if catalog is None or not catalog.all_nodes():
            return
        all_tasks = self.tasks.list_tasks(pid)
        alignment = compute_goal_alignment(catalog, all_tasks)["task_alignment"]
        bound_ids = catalog_bound_task_ids(catalog)
        if is_task_orphaned_gate(
            cur,
            alignment_entry=alignment.get(tid),
            bound_task_ids=bound_ids,
            gate_scope_labels=policy["gate_scope_labels"],
            non_gate_labels=policy["non_gate_labels"],
        ):
            raise DetailedConflictError(
                f"orphaned gate task '{tid}': bind it to a goal_catalog node, add it to a bound task's depends_on, "
                "or select an appropriate non-gate track.",
                {"task_id": tid, "candidate_tracks": [track for track in TASK_TRACK_CHOICES if track != "gate"]},
            )

    def _handle_claim_task(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        principal = self._authenticate(headers, "tasks:write", pid)  # type: ignore[attr-defined]
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        self._check_claim_orphan_gate(pid, tid, owner_thread=body.get("owner_thread"))
        try:
            rec = self.tasks.claim_task(
                pid, tid,
                exclusive_paths=body.get("exclusive_paths", ()),
                owner_thread=body.get("owner_thread"),
                harness=body.get("harness"),
                author_model=str(body.get("author_model") or "").strip() or None,
                author_principal=principal.name if self.auth is not None else None,
                lease_seconds=body.get("lease_seconds"),
            )
        except ConflictError as exc:
            # The claim transaction already advanced the watermark for an actual lease conflict.
            if str(exc).startswith("path lease conflict:"):
                self._maybe_trigger_event_patrol(pid, reason="claim_conflict")
            raise
        return with_observation_offer(self, rec, {"task": rec.to_dict()})

    def _handle_heartbeat_task(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        self._authenticate(headers, "tasks:write", pid)  # type: ignore[attr-defined]
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        rec = self.tasks.heartbeat_task(pid, tid, claim_token=str(body["claim_token"]),
                                        lease_seconds=body.get("lease_seconds", 3600.0))
        return with_observation_offer(self, rec, {"task": rec.to_dict(), **build_spec_status(rec.context, state=rec.state)})

    def _handle_task_spec_rev(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        self._authenticate(headers, "tasks:read", pid)  # type: ignore[attr-defined]
        rec = self.tasks.get(pid, tid)
        spec_status = build_spec_status(rec.context, state=rec.state)
        payload: dict[str, Any] = {
            "project_id": pid,
            "task_id": tid,
            "state": rec.state,
            "owner_thread": rec.owner_thread,
            "claim_token": rec.claim_token,
            "claimed_at": rec.context.get("claimed_at"),
            "updated_at": rec.updated_at,
            **spec_status,
        }
        return with_observation_offer(self, rec, payload) if query.get("path_observation") == "1" else HttpResponse(200, payload)

    def _handle_ack_task_spec(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        self._authenticate(headers, "tasks:write", pid)  # type: ignore[attr-defined]
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        raw_ct = body.get("claim_token")
        if not isinstance(raw_ct, str) or not raw_ct.strip():
            raise ValidationError("claim_token is required")
        raw_rev = body.get("expected_rev")
        if type(raw_rev) is not int or raw_rev < 1:
            raise ValidationError("expected_rev must be an integer >= 1")
        rec = self.tasks.ack_task_spec(
            pid,
            tid,
            claim_token=raw_ct.strip(),
            expected_rev=raw_rev,
        )
        return HttpResponse(200, {"task": rec.to_dict(), **build_spec_status(rec.context, state=rec.state)})

    def _handle_evidence_wait(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        principal = self._authenticate(headers, "tasks:write", pid)
        body = self._parse_json(raw_body)
        task = self.tasks.set_evidence_wait(
            pid, tid, reason=body.get("reason"), commit_sha=body.get("commit_sha"),
            earliest_check_at=body.get("earliest_check_at"), evidence_refs=body.get("evidence_refs", ()),
            actor=principal.name,
        )
        return HttpResponse(200, {"task": task.to_dict()})

    def _handle_rebuttal(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        principal = self._authenticate(headers, "tasks:write", pid)
        body = self._parse_json(raw_body)
        task = self.tasks.record_rework_rebuttal(
            pid, tid, finding_id=body.get("finding_id"), commit_sha=body.get("commit_sha"),
            evidence=body.get("evidence"), summary=body.get("summary", ""), actor=principal.name,
        )
        return HttpResponse(200, {"task": task.to_dict()})

    def _handle_release_task_paths(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        principal = self._authenticate(headers, "tasks:write", pid)  # type: ignore[attr-defined]
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        raw_ct = body.get("claim_token")
        if not isinstance(raw_ct, str) or not raw_ct.strip():
            raise ValidationError("claim_token is required")
        raw_paths = body.get("paths")
        if not isinstance(raw_paths, list) or not raw_paths:
            raise ValidationError("paths must be a non-empty list of relative paths")
        rec, released = self.tasks.release_task_paths(
            pid,
            tid,
            claim_token=raw_ct.strip(),
            paths=raw_paths,
            reason=str(body.get("reason") or "").strip() or None,
            actor=principal.name,
        )
        if released:
            self._record_patrol_event(pid, reason="task_release_paths")
        return HttpResponse(
            200,
            {
                "task": rec.to_dict(),
                "released_paths": released,
                **build_spec_status(rec.context, state=rec.state),
            },
        )

    def _handle_complete_task(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        bypass_acceptance = self._parse_strict_bool(body, "bypass_acceptance", False)
        scope = "projects:write" if bypass_acceptance else "tasks:write"
        actor = self._authenticate(headers, scope, pid).name  # type: ignore[attr-defined]
        return self._complete_task_impl(
            pid, tid, body, actor=actor, require_operator=lambda: self._authenticate(headers, "projects:write", pid),
        )

    def _complete_task_impl(self, pid, tid, body, **kwargs):
        return HttpResponse(200, task_workflow.complete_task_impl(self, pid, tid, body, **kwargs))

    def _handle_fail_task(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        self._authenticate(headers, "tasks:write", pid)  # type: ignore[attr-defined]
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        expected_ct = str(body.get("claim_token") or "").strip() or None
        with self.db.write() as conn:
            rec = self.tasks.record_failure(
                pid,
                tid,
                reason=str(body.get("reason", "unknown")),
                expected_claim_token=expected_ct,
                conn=conn,
            )
            if rec.state == "escalated":
                self._enqueue_task_operator_notification_in_tx(conn, pid, rec, event_kind="task_escalated")  # type: ignore[attr-defined]
        return HttpResponse(200, {"task": rec.to_dict()})

    def _handle_requeue_task(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        actor = self._authenticate(headers, "tasks:write", pid).name  # type: ignore[attr-defined]
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        return self._requeue_task_impl(
            pid, tid, body, actor=actor, require_operator=lambda: self._authenticate(headers, "projects:write", pid),
        )

    def _requeue_task_impl(self, pid: str, tid: str, body: dict[str, Any], *, actor: str, require_operator=None) -> HttpResponse:
        return HttpResponse(200, task_workflow.requeue_task_impl(self, pid, tid, body, actor=actor, require_operator=require_operator))

    def _handle_cancel_task(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        principal = self._authenticate(headers, "tasks:write", pid)
        return self._cancel_task_impl(pid, params["tid"], self._parse_json(raw_body), actor=principal.name)

    _parse_optional_defer_until = staticmethod(task_workflow.parse_optional_defer_until)

    def _cancel_task_impl(self, pid: str, tid: str, body: dict[str, Any], *, actor: str) -> HttpResponse:
        for key in ("reason", "claim_token"):
            if body.get(key) is not None and not isinstance(body[key], str):
                raise ValidationError(f"{key} must be a string")
        self.tasks.cancel_task(pid, tid, reason=body.get("reason"), expected_claim_token=body.get("claim_token"), actor=actor)
        self._refresh_goal_alignment_best_effort(pid)
        self._record_patrol_event(pid, reason="task_cancelled")
        self._suppress_task_operator_notifications(pid, tid, reason="task_cancelled")  # type: ignore[attr-defined]
        rec = self.tasks.get(pid, tid)
        return HttpResponse(200, {"task": rec.to_dict()})

    def _block_task_impl(self, pid: str, tid: str, body: dict[str, Any], *, actor: str) -> HttpResponse:
        reason = str(body.get("reason") or "").strip()
        if not reason:
            raise ValidationError("reason is required to block a task")
        block_kind = normalize_block_kind(body.get("block_kind"), default=DEFAULT_BLOCK_KIND)
        defer_until = self._parse_optional_defer_until(body)
        expected_ct = str(body.get("claim_token") or "").strip() or None
        rec = self.tasks.block_task(
            pid,
            tid,
            actor=actor,
            reason=reason,
            block_kind=block_kind,
            defer_until=defer_until,
            expected_claim_token=expected_ct,
        )
        self._record_patrol_event(pid, reason="task_blocked")
        return HttpResponse(200, {"task": rec.to_dict()})

    def _handle_block_task(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        actor = self._authenticate(headers, "tasks:write", pid).name  # type: ignore[attr-defined]
        return self._block_task_impl(pid, tid, self._parse_json(raw_body), actor=actor)  # type: ignore[attr-defined]

    def _unblock_task_impl(self, pid: str, tid: str, body: dict[str, Any], *, actor: str) -> HttpResponse:
        note = body.get("note")
        if note is not None and not isinstance(note, str):
            raise ValidationError("note must be a string")
        rec = self.tasks.unblock_task(pid, tid, note=note, actor=actor)
        self._record_patrol_event(pid, reason="task_unblocked")
        self._suppress_task_operator_notifications(pid, tid, reason="task_unblocked")  # type: ignore[attr-defined]
        return HttpResponse(200, {"task": rec.to_dict()})

    def _handle_unblock_task(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        actor = self._authenticate(headers, "tasks:write", pid).name  # type: ignore[attr-defined]
        return self._unblock_task_impl(pid, tid, self._parse_json(raw_body), actor=actor)

    def _escalate_task_impl(
        self,
        pid: str,
        tid: str,
        body: dict[str, Any],
        *,
        actor: str,
        default_source_kind: str = "api",
    ) -> HttpResponse:
        if "signoff_pending" in body and body["signoff_pending"] is not None:
            raise ValidationError("signoff_pending is server-managed and cannot be supplied via /escalate")
        raw_reason = body.get("reason")
        if raw_reason is None:
            reason = "human_decision_required"
        else:
            if not isinstance(raw_reason, str) or not raw_reason.strip():
                raise ValidationError("reason must be a non-empty string when provided")
            reason = raw_reason.strip()
        raw_questions = body.get("questions")
        questions: list[dict[str, Any]] | None = None
        if raw_questions is not None:
            questions = normalize_decision_questions(
                raw_questions,
                allowed_option_actions=SAFE_ESCALATION_OPTION_ACTIONS,
            )
        esc_kind = normalize_escalation_kind(
            body.get("escalation_kind"),
            allow_server_only=False,
        )
        raw_ct = body.get("claim_token")
        if raw_ct is not None and not isinstance(raw_ct, str):
            raise ValidationError("claim_token must be a string")
        expected_ct = raw_ct.strip() if isinstance(raw_ct, str) and raw_ct.strip() else None
        allow_replace = self._parse_strict_bool(body, "allow_replace_decision", True)
        parsed_source: dict[str, str] = {}
        for body_key, meta_key in (
            ("source_harness", "harness"),
            ("source_session_id", "session_id"),
            ("source_session_label", "session_label"),
        ):
            raw_val = body.get(body_key)
            if raw_val is not None:
                if not isinstance(raw_val, str):
                    raise ValidationError(f"{body_key} must be a string")
                clean_val = raw_val.strip()
                if clean_val:
                    parsed_source[meta_key] = clean_val
        if default_source_kind == "ui":
            esc_meta: dict[str, Any] = {"source_kind": "ui", "actor": actor}
            if parsed_source.get("session_label"):
                esc_meta["session_label"] = parsed_source["session_label"]
        else:
            eff_source_kind = (
                "session"
                if (parsed_source.get("session_id") or parsed_source.get("harness"))
                else "api"
            )
            esc_meta = {"source_kind": eff_source_kind, "actor": actor, **parsed_source}
        with self.db.write() as conn:
            rec = self.tasks.escalate_task(
                pid,
                tid,
                reason=reason,
                questions=questions,
                signoff_pending=None,
                escalation_kind=esc_kind,
                escalation_meta=esc_meta,
                expected_claim_token=expected_ct,
                conn=conn,
                allow_replace_decision=allow_replace,
                actor=actor,
            )
            self._enqueue_task_operator_notification_in_tx(conn, pid, rec, event_kind="task_escalated")  # type: ignore[attr-defined]
        self._record_patrol_event(pid, reason="task_escalated")  # type: ignore[attr-defined]
        return HttpResponse(200, {"task": rec.to_dict()})

    def _handle_escalate_task(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        principal = self._authenticate(headers, "tasks:write", pid)  # type: ignore[attr-defined]
        return self._escalate_task_impl(
            pid, tid, self._parse_json(raw_body), actor=principal.name, default_source_kind="api"
        )


    def _resolve_decision_action(self, pid: str, tid: str, body: dict[str, Any]) -> str:
        raw_action = str(body.get("action") or "").strip().lower()
        if raw_action and raw_action != "requeue":
            return raw_action
        answers = body.get("answers") if isinstance(body.get("answers"), list) else []
        if not answers:
            if not raw_action:
                raise ValidationError("decision requires an action or nonempty answers")
            return raw_action
        for ans in answers:
            if not isinstance(ans, dict):
                continue
            ans_act = str(ans.get("action") or "").strip().lower()
            if ans_act == "requeue":
                raw_action = "requeue"
            elif ans_act:
                return ans_act
        task = self.tasks.get(pid, tid)
        q_list = (
            task.context.get("decision_questions")
            if isinstance(task.context.get("decision_questions"), list)
            else []
        )
        q_by_id: dict[str, dict[str, Any]] = {}
        all_opts: list[dict[str, Any]] = []
        for q in q_list:
            if not isinstance(q, dict):
                continue
            qid = str(q.get("id") or "").strip()
            if qid:
                q_by_id[qid] = q
            for opt in q.get("options") or []:
                if isinstance(opt, dict):
                    all_opts.append(opt)
        for ans in answers:
            if not isinstance(ans, dict):
                continue
            qid = str(ans.get("question_id") or ans.get("id") or "").strip()
            cand_opts = (
                [o for o in (q_by_id[qid].get("options") or []) if isinstance(o, dict)]
                if qid and qid in q_by_id
                else all_opts
            )
            explicit_ids: list[str] = []
            raw_oid = ans.get("option_id")
            if isinstance(raw_oid, str) and raw_oid.strip():
                explicit_ids.append(raw_oid.strip())
            for sid in ans.get("selected_ids") or ():
                if isinstance(sid, str) and sid.strip():
                    explicit_ids.append(sid.strip())
            for oid in explicit_ids:
                for opt in cand_opts:
                    if str(opt.get("id") or "").strip() == oid:
                        opt_action = str(opt.get("action") or "").strip().lower()
                        if opt_action == "requeue":
                            raw_action = "requeue"
                        elif opt_action:
                            return opt_action
            selected_vals = [str(s).strip() for s in (ans.get("selected") or []) if str(s).strip()]
            if not selected_vals:
                continue
            for sel in selected_vals:
                for opt in cand_opts:
                    opt_action = str(opt.get("action") or "").strip().lower()
                    if not opt_action:
                        continue
                    if (
                        sel == str(opt.get("id") or "").strip()
                        or sel == str(opt.get("label") or "").strip()
                        or sel.lower() == opt_action
                    ):
                        if opt_action == "requeue":
                            raw_action = "requeue"
                        else:
                            return opt_action
        if not raw_action:
            raise ValidationError("answers must identify a current option or a decision action")
        return raw_action

    def _submit_decision_impl(self, pid, tid, body, **kwargs):
        return HttpResponse(200, task_decisions.submit_decision(self, pid, tid, body, **kwargs))
    def _settle_task_decision(self, pid, tid, body, **kwargs):
        return HttpResponse(200, task_decisions.settle_task_decision(self, pid, tid, body, **kwargs))

    def _handle_submit_decision(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        raw_action = str(body.get("action") or "").strip().lower()
        if raw_action in OPERATOR_PRIVILEGED_DECISION_ACTIONS:
            resolved_action = raw_action
            principal = self._authenticate(headers, "projects:write", pid)  # type: ignore[attr-defined]
        else:
            principal = self._authenticate(headers, "tasks:write", pid)  # type: ignore[attr-defined]
            resolved_action = self._resolve_decision_action(pid, tid, body)
            if resolved_action in OPERATOR_PRIVILEGED_DECISION_ACTIONS:
                principal = self._authenticate(headers, "projects:write", pid)  # type: ignore[attr-defined]
        return self._submit_decision_impl(
            pid,
            tid,
            body,
            authorized_action=resolved_action,
            require_operator=lambda: self._authenticate(headers, "projects:write", pid),
            actor=principal.name,
        )

    def _handle_sync_github_issues(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "tasks:write", pid)  # type: ignore[attr-defined]
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        return self._sync_github_impl(pid, body)

    def _sync_github_impl(self, pid: str, body: dict[str, Any]) -> HttpResponse:
        state = str(body.get("state") or "open")
        labels = tuple(str(x) for x in (body.get("labels") or ()))
        max_pages = int(body.get("max_pages", 5))
        report = sync_issues_to_board(
            self.projects,
            self.tasks,
            self.github,
            pid,
            state=state,
            labels=labels,
            max_pages=max_pages, plugins=self.plugins,
        )
        self.record_github_sync_status(
            pid,
            {
                "ok": True,
                "synced_at": report.get("synced_at"),
                "fetched": report.get("fetched", 0),
                "not_modified": bool(report.get("not_modified", False)),
                "rate_limit": report.get("rate_limit") or self.github.rate_limit_snapshot(),
                "error": None,
            },
        )
        return HttpResponse(200, {"sync": report})

    def _progress_with_overall(self, pid: str, tasks_records: list[Any] | None = None) -> dict[str, Any]:
        summary = self.tasks.progress_summary(pid)
        kv = self.db.kv_get(pid, "github_progress", "summary")
        gh_counts = kv[1] if (kv is not None and isinstance(kv[1], dict)) else None
        t_list = tasks_records if tasks_records is not None else self.tasks.list_tasks(pid)
        overall = compute_overall_progress(t_list, gh_counts)
        if overall is not None:
            summary["overall"] = overall
        proj = self.projects.get(pid)
        catalog = load_project_goal_catalog(proj.spec)
        if catalog is not None:
            al_rep = compute_goal_alignment(catalog, t_list)
            summary["goal_catalog"] = al_rep["catalog"]
            summary["alignment_drifts"] = al_rep["drifts"]
            summary["tracks"] = al_rep["tracks"]
            summary["_task_alignment"] = al_rep["task_alignment"]
        summary["dependency_graph"] = build_dependency_graph(t_list)
        if isinstance(proj.spec.config, dict) and proj.spec.config.get("milestone_views"):
            mv_report = compute_milestone_views(proj.spec, t_list)
            if mv_report["views"]:
                summary["milestone_views"] = mv_report
        return summary

    def _handle_progress(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "tasks:read", pid)  # type: ignore[attr-defined]
        records = self.tasks.list_tasks(pid)
        summary = self._progress_with_overall(pid, records)
        return HttpResponse(200, rework_metrics.public_progress(self.db, pid, records, summary))

    def _handle_goal_orchestration(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "tasks:read", pid)  # type: ignore[attr-defined]
        return HttpResponse(200, query_goal_orchestration(self, pid, query))
