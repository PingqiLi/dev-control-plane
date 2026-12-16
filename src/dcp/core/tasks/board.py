"""Core `TaskBoard` combining CAS body storage, GitHub sync state, local ID migration, and leases."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from sqlite3 import Connection
from typing import Any

from ..db import StateDB
from ..errors import ConflictError, NotFoundError, ValidationError
from ..projects import ProjectRegistry
from ..schema import (
    canonical_text,
    check_finite_number,
    check_git_sha,
    check_positive_int,
    check_text,
    loads_strict_json,
    require,
)
from .board_views import TaskBoardViewsMixin, _is_rework_task
from .cas_body import TaskCasBodyMixin
from .fsm import (
    DEFAULT_BLOCK_KIND,
    normalize_block_kind,
)
from .leases import TaskLeasesMixin
from .path_reservations import load_project_config, replace_task_paths
from .path_observations import PathObservationMixin
from .migration import TaskMigrationMixin
from .models import (
    MAX_EXPLICIT_SEQ_JUMP,
    MAX_LOCAL_TASK_NUMBER,
    MAX_TASK_LABELS,
    MAX_TASK_TEXT_CHARS,
    TaskRecord,
    TaskSpec,
    _CANONICAL_LOCAL_TASK_ID_RE,
    _SEMANTIC_LOCAL_TASK_ID_RE,
    _UNSET,
    _is_github_task,
    _linked_issue_num_for,
    _matches_label_filters,
    bump_task_spec_rev,
    changed_spec_fields,
    compute_path_cluster,
    has_active_delivery_fence,
    normalize_acceptance_items,
    normalize_depends_on,
    normalize_owned_paths,
    normalize_task_labels,
    normalize_task_text,
    parse_semantic_local_task_id,
    paths_overlap,
    resolve_prefix_for_labels,
    validate_max_auto_retries,
    validate_priority,
    validate_task_id,
)
from .sync_state import TaskSyncStateMixin
from .typed_dependencies import (
    has_hard_dependency_cycle,
    normalize_dependency_links,
    normalize_standalone_reason,
    resolve_dependency_link_aliases,
    start_dependencies_satisfied,
)


@dataclass
class _ConsolidationGroup:
    members: list[TaskRecord]
    is_gate: bool
    paths: set[str]
    clusters: set[str]
    semantic_keys: set[str]
    labels: set[str]
    item_count: int

    @classmethod
    def from_task(cls, task: TaskRecord, gate_ids: set[str]) -> _ConsolidationGroup:
        ctx = task.context
        labels = set(ctx.get("labels") or ())
        folded = {label.casefold() for label in labels}
        alignment = ctx.get("goal_alignment")
        if not isinstance(alignment, dict):
            alignment = {}
        is_gate = (
            task.task_id in gate_ids
            or alignment.get("track") == "goal"
            or bool(alignment.get("blocks_goal_tasks"))
        )
        if alignment.get("track") == "post-gate" or any("post-gate" in label for label in folded):
            is_gate = False
        semantic_keys: set[str] = set()
        if len(task.owned_paths) <= 4:
            semantic_keys = {
                label for label in folded
                if not label.startswith(("review:", "priority:", "scope:", "env:", "track:", "status:"))
                and label not in ("post-gate", "bug", "roadmap", "chore", "maintenance")
            }
            prefix = parse_semantic_local_task_id(task.task_id)
            if prefix:
                semantic_keys.add(prefix[0])
        return cls(
            members=[task], is_gate=is_gate, paths=set(task.owned_paths),
            clusters={compute_path_cluster(path) for path in task.owned_paths},
            semantic_keys=semantic_keys, labels=labels, item_count=max(1, len(task.acceptance)),
        )

    def absorb(self, other: _ConsolidationGroup) -> None:
        self.members.extend(other.members)
        self.paths.update(other.paths)
        self.clusters.update(other.clusters)
        self.semantic_keys.intersection_update(other.semantic_keys)
        self.labels.update(other.labels)
        self.item_count += other.item_count

    def compatible_with(self, other: _ConsolidationGroup) -> bool:
        if self.is_gate != other.is_gate:
            return False
        return (
            not self.clusters.isdisjoint(other.clusters)
            or not self.semantic_keys.isdisjoint(other.semantic_keys)
            or any(paths_overlap(a, b) for a in self.paths for b in other.paths)
        )

    def to_plan(self) -> dict[str, Any]:
        members = self.members
        ids = [t.task_id for t in members]
        common_clusters = self.clusters.copy()
        for task in members:
            common_clusters.intersection_update(compute_path_cluster(p) for p in task.owned_paths)
        cluster = min(common_clusters or self.semantic_keys or self.clusters, default="root")
        description = "\n".join(f"- {t.task_id}: {t.title}" for t in members)
        if len(description) > MAX_TASK_TEXT_CHARS:
            description = f"Complete the {len(ids)} tasks listed in consolidated_children."
        return {
            "cluster": cluster,
            "is_gate": self.is_gate,
            "member_task_ids": ids,
            "suggested_title": f"Consolidate {len(ids)} tasks in {cluster}"[:300].rstrip(),
            "priority": min(t.priority for t in members),
            "owned_paths": sorted(self.paths),
            "depends_on": sorted({dep for t in members for dep in t.depends_on}.difference(ids)),
            "labels": sorted(self.labels),
            "acceptance": [item for t in members for item in (t.acceptance or (t.title,))],
            "exploratory_acceptance": list(dict.fromkeys(item for t in members for item in t.exploratory_acceptance)),
            "description": description,
            "children_meta": [{"task_id": t.task_id, "title": t.title} for t in members],
        }


class TaskBoard(
    TaskBoardViewsMixin, TaskCasBodyMixin, TaskSyncStateMixin,
    TaskMigrationMixin, TaskLeasesMixin, PathObservationMixin,
):
    """Project-scoped deterministic Task DAG + path lease manager."""

    _replace_task_paths = staticmethod(replace_task_paths)

    def __init__(self, db: StateDB, *, land_checklist: Callable[[TaskRecord], dict[str, Any]] | None = None) -> None:
        self.land_checklist = land_checklist
        self.db = db
        self.cas = db.cas

    def _replace_description_pins(
        self, conn: Connection, project_id: str, task_id: str, digest: str | None, ts: float,
        *, bucket: bool = False,
    ) -> None:
        self._apply_task_text_pin(conn, project_id, task_id, "description", digest, ts)
        owner = f"{project_id}:{task_id}"
        previous = conn.execute(
            "DELETE FROM cas_pins WHERE owner_type = 'task_description' AND owner_id = ?", (owner,),
        )
        if digest and (bucket or previous.rowcount):
            self.db.pin_cas(conn, "task_description", owner, [digest], now=ts)

    def append_to_open_bucket(
        self,
        project_id: str,
        *,
        bucket_key: str,
        new_paths: Iterable[str] = (),
        new_acceptance: Iterable[str] = (),
        append_description: str = "",
        priority: int | None = None,
        add_labels: Iterable[str] = (),
        source_meta: dict[str, Any] | None = None,
        max_paths: int = 10,
        max_acceptance: int = 12,
        max_domains: int = 2,
        actor: str = "local",
        now: float | None = None,
    ) -> TaskRecord | None:
        """Append one ingress item atomically, returning None when it needs a new bucket."""
        ts = time.time() if now is None else now
        with self.db.write() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND state = 'ready' AND owner_thread IS NULL "
                "AND json_type(context_json, '$.consolidation_open') = 'true' "
                "AND json_extract(context_json, '$.consolidation_bucket') = ? "
                "ORDER BY priority, created_at, task_id", (project_id, bucket_key),
            )
            for row in rows:
                task = TaskRecord.from_row(row)
                ctx = task.context
                if not (ctx.get("consolidated_into") or _is_rework_task(ctx) or has_active_delivery_fence(ctx, now=ts)):
                    break
            else:
                return None

            paths = normalize_owned_paths([*task.owned_paths, *new_paths])
            acceptance = list(dict.fromkeys(normalize_acceptance_items([*task.acceptance, *new_acceptance])))
            domains = {p.split("/", 1)[0] for p in paths if p}
            if len(paths) > max_paths or len(acceptance) > max_acceptance or len(domains) > max_domains:
                return None
            new_priority = task.priority if priority is None else min(task.priority, validate_priority(priority))
            ctx["labels"] = list(normalize_task_labels([*(ctx.get("labels") or ()), *add_labels]))
            if source_meta is not None:
                ctx.setdefault("merged_sources", []).append(source_meta)
            if len(paths) >= max_paths or len(acceptance) >= max_acceptance:
                ctx["consolidation_open"] = False
            current = self.read_task_text(project_id, task.task_id, "description")
            if current["status"] == "missing_cas":
                raise ConflictError(f"cannot append to missing description for {task.task_id}")
            digest = current["cas_sha256"]
            if append_description:
                addition = normalize_task_text(append_description)
                body = "\n\n---\n\n".join(part for part in (current["text"], addition) if part)
                if len(body) > MAX_TASK_TEXT_CHARS:
                    return None
                digest, size, excerpt = self._stage_task_text(body)
                self._apply_text_slot_meta(ctx, "description", digest, size, excerpt)
            if digest:
                self._replace_description_pins(conn, project_id, task.task_id, digest, ts, bucket=True)
            conn.execute(
                "UPDATE tasks SET owned_paths_json = ?, acceptance_json = ?, priority = ?, "
                "context_json = ?, updated_at = ? WHERE project_id = ? AND task_id = ?",
                (canonical_text(paths), canonical_text(acceptance), new_priority, canonical_text(ctx),
                 ts, project_id, task.task_id),
            )
            self.db.append_audit(
                project_id=project_id, entity_type="task", entity_id=task.task_id, action="task.bucket_append",
                actor=actor, reason=bucket_key, diff={"paths": len(paths), "acceptance": len(acceptance)},
                now=ts, conn=conn,
            )
            return self.get(project_id, task.task_id, conn=conn)

    def _consolidation_groups(
        self, project_id: str, task_ids: Sequence[str] | None, max_paths: int | None, max_domains: int,
        max_items: int, min_group_size: int, gate_task_ids: Iterable[str], ts: float,
    ) -> list[_ConsolidationGroup]:
        gate_ids = set(gate_task_ids)
        groups: list[_ConsolidationGroup] = []
        if max_paths is None:
            settings = ProjectRegistry(self.db).get(project_id).spec.config.get("tasks", {})
            require(isinstance(settings, dict), "tasks configuration must be an object")
            max_paths = check_positive_int(settings.get("consolidation_max_paths", 6), "tasks.consolidation_max_paths")

        def fits(paths: set[str], items: int) -> bool:
            return (len(paths) <= max_paths and items <= max_items
                    and len({p.split("/", 1)[0] for p in paths}) <= max_domains)

        query = "SELECT * FROM tasks WHERE project_id = ? AND state = 'ready' AND owner_thread IS NULL"
        params = [project_id]
        if task_ids is not None:
            query += " AND task_id IN (SELECT value FROM json_each(?))"
            params.append(canonical_text(list(task_ids)))
        with self.db.read() as conn:
            rows = conn.execute(query + " ORDER BY priority, created_at, task_id", params).fetchall()
        for row in rows:
            task = TaskRecord.from_row(row)
            ctx = task.context
            if (
                _is_rework_task(ctx) or ctx.get("consolidated_into") or "consolidated_children" in ctx
                or ctx.get("source") == "consolidation" or has_active_delivery_fence(ctx, now=ts)
            ):
                continue
            if task_ids is None and not (
                ctx.get("source") in ("acceptance_proposal", "rework_followup")
                or task.task_id.startswith("review-")
                or {"review:followup", "review:out-of-scope"}.intersection(ctx.get("labels") or ())
            ):
                continue
            candidate = _ConsolidationGroup.from_task(task, gate_ids)
            if not fits(candidate.paths, candidate.item_count):
                continue
            for group in groups:
                if (
                    group.compatible_with(candidate)
                    and fits(group.paths | candidate.paths, group.item_count + candidate.item_count)
                    and len(group.labels | candidate.labels) <= MAX_TASK_LABELS
                ):
                    group.absorb(candidate)
                    break
            else:
                groups.append(candidate)
        return [g for g in groups if len(g.members) >= min_group_size]

    def plan_consolidation(
        self, project_id: str, *, task_ids: Sequence[str] | None = None, max_paths: int | None = None,
        max_domains: int = 2, max_items: int = 12, min_group_size: int = 2,
        gate_task_ids: set[str] | Sequence[str] = (),
    ) -> list[dict[str, Any]]:
        """Preview first-fit groups in priority and creation order."""
        groups = self._consolidation_groups(
            project_id, task_ids, max_paths, max_domains, max_items, min_group_size, gate_task_ids, time.time(),
        )
        return [group.to_plan() for group in groups]

    def consolidate_tasks(
        self, project_id: str, *, task_ids: Sequence[str] | None = None, max_paths: int | None = None,
        max_domains: int = 2, max_items: int = 12, min_group_size: int = 2,
        prefix_rules: Iterable[dict[str, Any]] | None = None, gate_task_ids: set[str] | Sequence[str] = (),
        dry_run: bool = False, actor: str = "local", now: float | None = None,
    ) -> dict[str, Any]:
        """Publish all umbrellas together if the planned member snapshots still match."""
        ts = time.time() if now is None else now
        groups = self._consolidation_groups(
            project_id, task_ids, max_paths, max_domains, max_items, min_group_size, gate_task_ids, ts,
        )
        plans = [group.to_plan() for group in groups]
        result = {"dry_run": bool(dry_run), "groups": plans, "created_tasks": [], "consolidated_member_ids": []}
        if dry_run or not groups:
            return result

        specs = []
        for plan in plans:
            spec = TaskSpec(
                title=plan["suggested_title"], priority=plan["priority"], depends_on=tuple(plan["depends_on"]),
                owned_paths=tuple(plan["owned_paths"]), labels=tuple(plan["labels"]),
                acceptance=tuple(plan["acceptance"]),
                exploratory_acceptance=tuple(plan.get("exploratory_acceptance") or ()),
                description=plan["description"],
                context={"source": "consolidation", "consolidated_children": plan["children_meta"]},
            )
            specs.append(self.prepare_task(spec))
        rules = tuple(prefix_rules or ())
        with self.db.write() as conn:
            for group, spec in zip(groups, specs, strict=True):
                for member in group.members:
                    if self.get(project_id, member.task_id, conn=conn) != member:
                        raise ConflictError(f"consolidation member changed: {member.task_id}")
                umbrella = self.insert_prepared_task(conn, project_id, spec, ts=ts, prefix_rules=rules, actor=actor)
                for member in group.members:
                    self._block_consolidated_member(conn, project_id, member, umbrella.task_id, actor, ts)
                    result["consolidated_member_ids"].append(member.task_id)
                result["created_tasks"].append(umbrella.to_dict())
        return result

    def allocate_local_task_id(self, project_id: str, *, prefix: str | None, conn: Connection | None = None) -> str:
        """Allocate the number separately when external evidence needs the ID before task creation."""
        ts = time.time()
        with (self.db.write() if conn is None else nullcontext(conn)) as conn:
            seq = self._ensure_project_local_numbers_in_tx(conn, project_id, ts)
            number = self._allocate_next_local_number_in_tx(conn, project_id, seq, ts, prefix=prefix)
        return f"{prefix or 'T'}-{number}"

    @staticmethod
    def _resolve_dependencies(conn: Any, project_id: str, task_id: str, deps: tuple[str, ...]) -> tuple[str, ...]:
        if not deps:
            return deps
        rows = conn.execute(
            "SELECT t.task_id, a.value AS alias, 'gh-' || json_extract(t.context_json, '$.issue_number') AS issue_ref "
            "FROM tasks t "
            "LEFT JOIN json_each(t.context_json, '$.legacy_task_ids') a WHERE t.project_id = ?1 "
            "AND (t.task_id IN (SELECT value FROM json_each(?2)) OR a.value IN (SELECT value FROM json_each(?2)) "
            "OR issue_ref IN (SELECT value FROM json_each(?2)))",
            (project_id, canonical_text(list(deps))),
        )
        existing = set()
        aliases = {}
        for row in rows:
            existing.add(row["task_id"])
            if row["issue_ref"]:
                aliases[row["issue_ref"]] = row["task_id"]
            aliases[row["alias"]] = row["task_id"]
        resolved = [d if d in existing else aliases.get(d, d) for d in deps]
        return normalize_depends_on(resolved, self_task_id=task_id)

    def prepare_task(self, spec: TaskSpec) -> TaskSpec:
        raw_tid = str(spec.task_id or "").strip()
        if raw_tid:
            raw_tid = validate_task_id(raw_tid, "task_id")
        clean_title = check_text(spec.title, "title", max_len=300)
        clean_priority = validate_priority(spec.priority)
        clean_retries = validate_max_auto_retries(spec.max_auto_retries)
        norm_deps = normalize_depends_on(spec.depends_on, self_task_id=raw_tid or None)
        norm_paths = normalize_owned_paths(spec.owned_paths)
        norm_ac = normalize_acceptance_items(spec.acceptance)
        clean_desc = normalize_task_text(spec.description, "description") if spec.description else ""
        ctx = dict(spec.context) if spec.context else {}
        raw_exp_ac = spec.exploratory_acceptance if spec.exploratory_acceptance else ctx.get("exploratory_acceptance", ())
        norm_exp_ac = normalize_acceptance_items(raw_exp_ac, field_name="exploratory_acceptance") if raw_exp_ac else ()
        if norm_exp_ac:
            ctx["exploratory_acceptance"] = list(norm_exp_ac)
        else:
            ctx.pop("exploratory_acceptance", None)
        raw_links = spec.dependency_links if spec.dependency_links else ctx.get("dependency_links")
        norm_links = normalize_dependency_links(raw_links, self_task_id=raw_tid or None) if raw_links else ()
        if norm_links:
            ctx["dependency_links"] = list(norm_links)
        else:
            ctx.pop("dependency_links", None)
        raw_standalone = spec.standalone_reason if spec.standalone_reason is not None else ctx.get("standalone_reason")
        norm_standalone = normalize_standalone_reason(raw_standalone)
        if norm_standalone:
            ctx["standalone_reason"] = norm_standalone
        else:
            ctx.pop("standalone_reason", None)
        merged_raw_labels: list[Any] = []
        if isinstance(ctx.get("labels"), (list, tuple)):
            merged_raw_labels.extend(ctx["labels"])
        if spec.labels:
            merged_raw_labels.extend(spec.labels)
        norm_labels = normalize_task_labels(merged_raw_labels) if merged_raw_labels else ()
        if norm_labels:
            ctx["labels"] = list(norm_labels)
        elif "labels" in ctx:
            ctx["labels"] = []

        digest, size, excerpt = self._stage_task_text(clean_desc)
        if digest:
            self._apply_text_slot_meta(ctx, "description", digest, size, excerpt)
        return TaskSpec(
            task_id=raw_tid, title=clean_title, priority=clean_priority, depends_on=norm_deps,
            owned_paths=norm_paths, acceptance=norm_ac, exploratory_acceptance=norm_exp_ac,
            dependency_links=norm_links, standalone_reason=norm_standalone,
            context=ctx, max_auto_retries=clean_retries,
            description=clean_desc, labels=norm_labels,
        )

    def add_task(
        self,
        project_id: str,
        spec: TaskSpec,
        *,
        prefix_rules: Iterable[dict[str, Any]] | None = None,
        blocked_reason: str | None = None,
        block_kind: str | None = None,
        defer_until: float | None = None,
        actor: str = "local",
        now: float | None = None,
    ) -> TaskRecord:
        check_text(project_id, "project_id", allow_whitespace=False)
        spec = self.prepare_task(spec)
        clean_blocked_reason: str | None = None
        if blocked_reason is not None:
            clean_blocked_reason = check_text(blocked_reason, "blocked_reason", max_len=500)
        if defer_until is not None and clean_blocked_reason is None:
            raise ValidationError("defer_until requires blocked_reason")
        if block_kind is not None and clean_blocked_reason is None:
            raise ValidationError("block_kind requires blocked_reason")
        norm_block_kind = (
            normalize_block_kind(block_kind, default=DEFAULT_BLOCK_KIND)
            if clean_blocked_reason is not None
            else None
        )
        ts = time.time() if now is None else now
        with self.db.write() as conn:
            return self.insert_prepared_task(
                conn,
                project_id,
                spec,
                prefix_rules=prefix_rules,
                blocked_reason=clean_blocked_reason,
                block_kind=norm_block_kind,
                defer_until=defer_until,
                actor=actor,
                ts=ts,
            )

    def insert_prepared_task(
        self, conn: Connection, project_id: str, spec: TaskSpec, *, ts: float,
        prefix_rules: Iterable[dict[str, Any]] | None = None,
        blocked_reason: str | None = None, block_kind: str | None = None,
        defer_until: float | None = None, actor: str = "local",
    ) -> TaskRecord:
        """Insert a validated, CAS-staged task as part of the caller's transaction."""
        ctx = dict(spec.context)
        desc_sha = ctx.get("description_cas_sha256") if spec.description else None
        proj = conn.execute(
            "SELECT 1 FROM projects WHERE project_id = ?", (project_id,)
        ).fetchone()
        if proj is None:
            raise NotFoundError(f"project not found: {project_id}")

        cur_seq = self._ensure_project_local_numbers_in_tx(conn, project_id, ts)
        assigned_local_num: int | None = None

        if not spec.task_id:
            semantic_prefix = resolve_prefix_for_labels(spec.labels, prefix_rules)
            assigned_local_num = self._allocate_next_local_number_in_tx(
                conn, project_id, cur_seq, ts, prefix=semantic_prefix
            )
            effective_tid = f"{semantic_prefix}-{assigned_local_num}" if semantic_prefix else f"T-{assigned_local_num}"
            ctx["local_number"] = assigned_local_num
        else:
            effective_tid = spec.task_id
            existing = conn.execute(
                "SELECT 1 FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, effective_tid),
            ).fetchone()
            if existing is not None:
                raise ConflictError(f"task already exists: {project_id}/{effective_tid}")
            if not _is_github_task(effective_tid, ctx):
                m_canon = _CANONICAL_LOCAL_TASK_ID_RE.fullmatch(effective_tid)
                m_sem = _SEMANTIC_LOCAL_TASK_ID_RE.fullmatch(effective_tid) if not m_canon else None
                if m_canon:
                    num_str = m_canon.group(1)
                    if len(num_str) > 1 and num_str.startswith("0"):
                        raise ValidationError(f"canonical local task_id must not have leading zeros: {effective_tid}")
                    req_num = int(num_str)
                    if req_num <= 0 or req_num > MAX_LOCAL_TASK_NUMBER:
                        raise ValidationError(
                            f"canonical local task_id must be in T-1..T-{MAX_LOCAL_TASK_NUMBER}: {effective_tid}"
                        )
                    holder = conn.execute(
                        "SELECT task_id FROM tasks WHERE project_id = ? AND local_number = ?",
                        (project_id, req_num),
                    ).fetchone()
                    if holder is not None:
                        raise ConflictError(
                            f"local task number T-{req_num} is already assigned to task '{holder['task_id']}'"
                        )
                    assigned_local_num = req_num
                    if cur_seq < req_num <= cur_seq + MAX_EXPLICIT_SEQ_JUMP:
                        self._set_local_seq_in_tx(conn, project_id, req_num, ts)
                elif m_sem and m_sem.group(1) != "GH":
                    num_str = m_sem.group(2)
                    if len(num_str) > 1 and num_str.startswith("0"):
                        raise ValidationError(f"semantic local task_id must not have leading zeros: {effective_tid}")
                    req_num = int(num_str)
                    if req_num <= 0 or req_num > MAX_LOCAL_TASK_NUMBER:
                        raise ValidationError(
                            f"semantic local task_id number must be in 1..{MAX_LOCAL_TASK_NUMBER}: {effective_tid}"
                        )
                    holder = conn.execute(
                        "SELECT task_id FROM tasks WHERE project_id = ? AND local_number = ?",
                        (project_id, req_num),
                    ).fetchone()
                    if holder is not None:
                        raise ConflictError(
                            f"local task number {req_num} is already assigned to task '{holder['task_id']}'"
                        )
                    assigned_local_num = req_num
                    if cur_seq < req_num <= cur_seq + MAX_EXPLICIT_SEQ_JUMP:
                        self._set_local_seq_in_tx(conn, project_id, req_num, ts)
                else:
                    assigned_local_num = self._allocate_next_local_number_in_tx(conn, project_id, cur_seq, ts)
                ctx["local_number"] = assigned_local_num

        if self._split_reserves(conn, project_id, effective_tid, assigned_local_num):
            raise ConflictError(f"task ID or local number reserved for split: {effective_tid}")
        deps = self._resolve_dependencies(conn, project_id, effective_tid, spec.depends_on)
        links = resolve_dependency_link_aliases(
            conn, project_id, effective_tid, spec.dependency_links, self._resolve_dependencies
        )
        if links:
            ctx["dependency_links"] = list(links)
        if (deps or links) and has_hard_dependency_cycle(conn, project_id, effective_tid, deps, links):
            raise ValidationError(f"dependency cycle detected while adding task {effective_tid}")

        # Check if all start dependencies are already satisfied (or create directly in atomic blocked state)
        if blocked_reason is not None:
            state = "blocked"
            ctx["block_kind"] = normalize_block_kind(block_kind, default=DEFAULT_BLOCK_KIND)
            ctx["blocked_since"] = ts
        else:
            state = "ready" if start_dependencies_satisfied(conn, project_id, deps, ctx) else "pending"
        conn.execute(
            "INSERT INTO tasks("
            "project_id, task_id, title, priority, state, depends_on_json, owned_paths_json, "
            "acceptance_json, context_json, max_auto_retries, local_number, blocked_reason, defer_until, "
            "created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                project_id,
                effective_tid,
                spec.title,
                spec.priority,
                state,
                canonical_text(list(deps)),
                canonical_text(list(spec.owned_paths)),
                canonical_text(list(spec.acceptance)),
                canonical_text(ctx),
                spec.max_auto_retries,
                assigned_local_num,
                blocked_reason,
                defer_until,
                ts,
                ts,
            ),
        )
        self.db.append_audit(
            project_id=project_id, entity_type="task", entity_id=effective_tid, action="task.add",
            actor=actor, reason=blocked_reason, diff={"state": {"before": None, "after": state}},
            now=ts, conn=conn,
        )
        if desc_sha:
            self._apply_task_text_pin(conn, project_id, effective_tid, "description", desc_sha, ts)
        row = conn.execute(
            "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
            (project_id, effective_tid),
        ).fetchone()
        return TaskRecord.from_row(row)

    def get(self, project_id: str, task_id: str, *, conn: Connection | None = None) -> TaskRecord:
        with (self.db.read() if conn is None else nullcontext(conn)) as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"task not found: {project_id}/{task_id}")
            return TaskRecord.from_row(row)

    @staticmethod
    def _has_dependency_cycle(
        conn: Any,
        project_id: str,
        task_id: str,
        new_deps: tuple[str, ...],
        new_links: tuple[dict[str, Any], ...] = (),
    ) -> bool:
        return has_hard_dependency_cycle(conn, project_id, task_id, new_deps, new_links)

    def update_task(
        self,
        project_id: str,
        task_id: str,
        *,
        title: Any = _UNSET,
        priority: Any = _UNSET,
        depends_on: Any = _UNSET,
        dependency_links: Any = _UNSET,
        standalone_reason: Any = _UNSET,
        owned_paths: Any = _UNSET,
        acceptance: Any = _UNSET,
        exploratory_acceptance: Any = _UNSET,
        max_auto_retries: Any = _UNSET,
        description: Any = _UNSET,
        labels: Any = _UNSET,
        add_labels: Any = _UNSET,
        remove_labels: Any = _UNSET,
        expected_description_cas_sha256: Any = _UNSET,
        track_github_drift_fields: frozenset[str] | None = None,
        actor: str = "local",
        reason: str | None = None,
        now: float | None = None,
    ) -> tuple[TaskRecord, dict[str, dict[str, Any]], int | None]:
        """Atomically update task content fields, validate path leases & DAG acyclicity, and write audit diff."""
        check_text(project_id, "project_id", allow_whitespace=False)
        check_text(task_id, "task_id", allow_whitespace=False)
        if all(
            v is _UNSET
            for v in (title, priority, depends_on, dependency_links, standalone_reason, owned_paths, acceptance,
                      exploratory_acceptance, max_auto_retries, description, labels, add_labels, remove_labels)
        ):
            raise ValidationError(
                "at least one updatable field (title, priority, depends_on, dependency_links, standalone_reason, "
                "owned_paths, acceptance, exploratory_acceptance, max_auto_retries, description, labels) is required"
            )

        clean_actor = check_text(str(actor or "local").strip(), "actor", max_len=128)
        clean_reason: str | None = None
        if reason is not None:
            r_txt = str(reason).strip()
            if r_txt:
                clean_reason = check_text(r_txt, "reason", max_len=500)

        new_title: str | None = None
        if title is not _UNSET:
            require(isinstance(title, str), "title must be a string")
            new_title = check_text(title.strip(), "title", max_len=300)

        new_priority = validate_priority(priority) if priority is not _UNSET else None
        new_deps = normalize_depends_on(depends_on, self_task_id=task_id) if depends_on is not _UNSET else None
        new_links = normalize_dependency_links(dependency_links, self_task_id=task_id) if dependency_links is not _UNSET else None
        new_standalone = normalize_standalone_reason(standalone_reason) if standalone_reason is not _UNSET else _UNSET
        new_paths = normalize_owned_paths(owned_paths) if owned_paths is not _UNSET else None
        new_ac = normalize_acceptance_items(acceptance) if acceptance is not _UNSET else None
        new_exp_ac = normalize_acceptance_items(exploratory_acceptance, field_name="exploratory_acceptance") if exploratory_acceptance is not _UNSET else None
        new_retries = validate_max_auto_retries(max_auto_retries) if max_auto_retries is not _UNSET else None
        incremental = add_labels is not _UNSET or remove_labels is not _UNSET
        if incremental and labels is not _UNSET:
            raise ValidationError("cannot combine labels with add_labels or remove_labels")
        for delta in (add_labels, remove_labels):
            if delta is not _UNSET and not isinstance(delta, (list, tuple)):
                raise ValidationError("label changes must be lists of strings")
        additions = normalize_task_labels(add_labels) if add_labels is not _UNSET else ()
        removals = set(normalize_task_labels(remove_labels)) if remove_labels is not _UNSET else set()
        if removals.intersection(additions):
            raise ValidationError("cannot add and remove the same label")
        new_labels = normalize_task_labels(labels) if labels is not _UNSET else None

        new_desc_staged: tuple[str | None, int, str] | None = None
        if description is not _UNSET:
            if description is None:
                clean_desc = ""
            else:
                clean_desc = normalize_task_text(description, "description")
            # Stage in CAS BEFORE acquiring the SQLite write lock.
            new_desc_staged = self._stage_task_text(clean_desc)

        exp_desc_sha: str | None = None
        check_exp_desc = expected_description_cas_sha256 is not _UNSET and description is not _UNSET
        if expected_description_cas_sha256 is not _UNSET and expected_description_cas_sha256 is not None:
            require(
                isinstance(expected_description_cas_sha256, str),
                "expected_description_cas_sha256 must be a string or null",
            )
            exp_desc_sha = expected_description_cas_sha256.strip() or None

        ts = time.time() if now is None else now
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"task not found: {project_id}/{task_id}")
            cur = TaskRecord.from_row(row)
            if cur.context.get("pending_split_settlement"):
                raise ConflictError(f"cannot edit task {task_id} during split settlement")
            if cur.state in ("done", "cancelled"):
                raise ConflictError(
                    f"cannot edit task {task_id} in terminal state '{cur.state}'; reopen via requeue first"
                )

            if new_paths is not None and new_paths != cur.owned_paths:
                fence = has_active_delivery_fence(cur.context, now=ts)
                if fence:
                    raise ConflictError(f"cannot edit owned_paths while {fence} is active")

            if check_exp_desc:
                cur_desc_sha = cur.context.get("description_cas_sha256") or None
                if cur_desc_sha != exp_desc_sha:
                    raise ConflictError(
                        "description changed concurrently; reload task detail before saving"
                    )

            eff_title = cur.title if new_title is None else new_title
            eff_priority = cur.priority if new_priority is None else new_priority
            if new_deps:
                new_deps = self._resolve_dependencies(conn, project_id, task_id, new_deps)
            eff_deps = cur.depends_on if new_deps is None else new_deps
            if new_links:
                new_links = resolve_dependency_link_aliases(conn, project_id, task_id, new_links, self._resolve_dependencies)
            eff_links = cur.dependency_links if new_links is None else new_links
            eff_standalone = cur.standalone_reason if new_standalone is _UNSET else new_standalone
            eff_paths = cur.owned_paths if new_paths is None else new_paths
            eff_ac = cur.acceptance if new_ac is None else new_ac
            eff_exp_ac = cur.exploratory_acceptance if new_exp_ac is None else new_exp_ac
            eff_retries = cur.max_auto_retries if new_retries is None else new_retries

            if ((new_deps is not None and eff_deps != cur.depends_on)
                    or (new_links is not None and eff_links != cur.dependency_links)):
                if has_hard_dependency_cycle(conn, project_id, task_id, eff_deps, eff_links):
                    raise ValidationError(f"dependency cycle detected involving task '{task_id}'")

            cur_labels = [str(x) for x in (cur.context.get("labels") or ()) if isinstance(x, str) and x.strip()]
            cur_desc_sha = cur.context.get("description_cas_sha256") or None
            if incremental:
                new_labels = normalize_task_labels([x for x in cur_labels if x not in removals] + list(additions))
            cur_desc_bytes = int(cur.context.get("description_bytes") or 0)

            eff_state = cur.state
            if new_deps is not None or new_links is not None or new_labels is not None:
                preview_ctx = {
                    **cur.context,
                    **({"labels": list(new_labels)} if new_labels is not None else {}),
                    **({"dependency_links": list(eff_links)} if eff_links else {"dependency_links": []}),
                }
                deps_ok = start_dependencies_satisfied(conn, project_id, eff_deps, preview_ctx)
                if cur.state == "pending" and deps_ok:
                    eff_state = "ready"
                elif cur.state == "ready" and not deps_ok:
                    eff_state = "pending"

            diff: dict[str, dict[str, Any]] = {}
            if eff_title != cur.title:
                diff["title"] = {"before": cur.title, "after": eff_title}
            if eff_priority != cur.priority:
                diff["priority"] = {"before": cur.priority, "after": eff_priority}
            if eff_deps != cur.depends_on:
                diff["depends_on"] = {"before": list(cur.depends_on), "after": list(eff_deps)}
            if eff_links != cur.dependency_links:
                diff["dependency_links"] = {"before": list(cur.dependency_links), "after": list(eff_links)}
            if eff_standalone != cur.standalone_reason:
                diff["standalone_reason"] = {"before": cur.standalone_reason, "after": eff_standalone}
            if eff_paths != cur.owned_paths:
                diff["owned_paths"] = {"before": list(cur.owned_paths), "after": list(eff_paths)}
            if eff_ac != cur.acceptance:
                diff["acceptance"] = {"before": list(cur.acceptance), "after": list(eff_ac)}
            if eff_exp_ac != cur.exploratory_acceptance:
                diff["exploratory_acceptance"] = {
                    "before": list(cur.exploratory_acceptance),
                    "after": list(eff_exp_ac),
                }
            if eff_retries != cur.max_auto_retries:
                diff["max_auto_retries"] = {"before": cur.max_auto_retries, "after": eff_retries}
            if new_labels is not None and list(new_labels) != cur_labels:
                diff["labels"] = {"before": cur_labels, "after": list(new_labels)}
            if new_desc_staged is not None:
                after_sha, after_bytes, after_excerpt = new_desc_staged
                if after_sha and after_sha == cur_desc_sha:
                    self.db.pin_cas(conn, "task_text", f"{project_id}:{task_id}:description", [after_sha], now=ts)
                if after_sha != cur_desc_sha:
                    diff["description"] = {
                        "before_sha256": cur_desc_sha,
                        "after_sha256": after_sha,
                        "before_bytes": cur_desc_bytes,
                        "after_bytes": after_bytes,
                        "after_excerpt": after_excerpt[:200],
                    }
            if eff_state != cur.state:
                diff["state"] = {"before": cur.state, "after": eff_state}

            if not diff:
                return cur, {}, None

            project_cfg = load_project_config(conn, project_id) if "labels" in diff else None
            spec_fields = changed_spec_fields(diff, project_config=project_cfg)
            if spec_fields:
                fence = has_active_delivery_fence(cur.context, now=ts)
                if fence:
                    raise ConflictError(f"cannot edit task spec while {fence} is active")

            ctx = dict(cur.context)
            # Preserve stable blocked_since across spec/note edits (backfilling legacy rows before updated_at advances).
            if cur.state == "blocked" and ctx.get("blocked_since") is None:
                ctx["blocked_since"] = float(cur.updated_at)
            if new_labels is not None and "labels" in diff:
                ctx["labels"] = list(new_labels)
            if new_exp_ac is not None and "exploratory_acceptance" in diff:
                if eff_exp_ac:
                    ctx["exploratory_acceptance"] = list(eff_exp_ac)
                else:
                    ctx.pop("exploratory_acceptance", None)
            if "dependency_links" in diff:
                if eff_links:
                    ctx["dependency_links"] = list(eff_links)
                else:
                    ctx.pop("dependency_links", None)
            if "standalone_reason" in diff:
                if eff_standalone:
                    ctx["standalone_reason"] = eff_standalone
                else:
                    ctx.pop("standalone_reason", None)
            if new_desc_staged is not None and "description" in diff:
                after_sha, after_bytes, after_excerpt = new_desc_staged
                self._apply_text_slot_meta(ctx, "description", after_sha, after_bytes, after_excerpt)
                self._replace_description_pins(conn, project_id, task_id, after_sha, ts)
            if spec_fields:
                bump_task_spec_rev(
                    ctx,
                    actor=clean_actor,
                    source="task_update",
                    fields=spec_fields,
                    summary=clean_reason or f"Updated {', '.join(spec_fields)}",
                    now=ts,
                    state=cur.state,
                )

            self._record_local_edit_drift(ctx, task_id, diff, track_github_drift_fields, ts)

            if "owned_paths" in diff:
                self._replace_task_paths(conn, cur, eff_paths, ctx, ts)

            history = [h for h in (ctx.get("edit_history") or []) if isinstance(h, dict)]
            history.append(
                {
                    "at": ts,
                    "actor": clean_actor,
                    "reason": clean_reason,
                    "changed_fields": sorted(diff.keys()),
                    "diff": diff,
                }
            )
            ctx["edit_history"] = history[-10:]

            if eff_state != cur.state:
                self.transition_internal(project_id, task_id, cur.state, eff_state, conn=conn, now=ts)
            conn.execute(
                "UPDATE tasks SET title = ?, priority = ?, depends_on_json = ?, "
                "acceptance_json = ?, max_auto_retries = ?, "
                "context_json = ?, updated_at = ? WHERE project_id = ? AND task_id = ?",
                (
                    eff_title,
                    eff_priority,
                    canonical_text(list(eff_deps)),
                    canonical_text(list(eff_ac)),
                    eff_retries,
                    canonical_text(ctx),
                    ts,
                    project_id,
                    task_id,
                ),
            )

            audit_id = self.db.append_audit(
                project_id=project_id,
                entity_type="task",
                entity_id=task_id,
                action="task.update",
                actor=clean_actor,
                reason=clean_reason,
                diff=diff,
                now=ts,
                conn=conn,
            )

            updated = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            return TaskRecord.from_row(updated), diff, audit_id

    def set_evidence_wait(
        self, project_id: str, task_id: str, *, reason: str, commit_sha: str | None = None,
        earliest_check_at: float | None = None, evidence_refs: Sequence[str] = (),
        actor: str = "local", now: float | None = None,
    ) -> TaskRecord:
        """Record a post-landing evidence wait and release any residual leases atomically."""
        reason = check_text(reason, "reason", max_len=1000)
        actor = check_text(actor, "actor", max_len=128)
        if commit_sha is not None:
            check_git_sha(commit_sha, "commit_sha")
        if earliest_check_at is not None:
            earliest_check_at = check_finite_number(earliest_check_at, "earliest_check_at")
        require(isinstance(evidence_refs, (list, tuple)) and len(evidence_refs) <= 16,
                "evidence_refs must be a list of up to 16 references")
        refs = [check_text(ref, "evidence_ref", max_len=512) for ref in evidence_refs]
        ts = time.time() if now is None else now
        with self.db.write() as conn:
            task = self.get(project_id, task_id, conn=conn)
            summary = task.context.get("completion_summary")
            landed_sha = summary.get("commit_sha") if isinstance(summary, dict) else None
            if task.state != "awaiting_acceptance" and not (task.state == "done" and landed_sha):
                raise ConflictError(f"task {task_id} must have landed before waiting for evidence")
            if has_active_delivery_fence(task.context, now=ts):
                raise ConflictError(f"cannot set evidence wait while delivery is active on {task_id}")
            if commit_sha and landed_sha and commit_sha != landed_sha:
                raise ConflictError("commit_sha does not match the landed commit")
            wait = {
                "reason": reason,
                "commit_sha": commit_sha or landed_sha,
                "earliest_check_at": earliest_check_at,
                "evidence_refs": refs,
                "set_at": ts,
                "actor": actor,
            }
            from ..coordination import CoordinationStore
            released = conn.execute(
                "DELETE FROM path_leases WHERE project_id = ? AND task_id = ? RETURNING path_prefix", (project_id, task_id),
            ).fetchall()
            CoordinationStore.notify_released(conn, project_id, task_id, ts)
            updated = self.update_task_context(project_id, task_id, {"evidence_wait": wait}, now=ts, conn=conn)
            self.db.append_audit(
                project_id=project_id, entity_type="task", entity_id=task_id, action="task.evidence_wait",
                actor=actor, reason=reason, diff={"evidence_wait": wait, "released_paths": sorted(r[0] for r in released)},
                now=ts, conn=conn,
            )
            return updated

    def record_rework_rebuttal(
        self, project_id: str, task_id: str, *, finding_id: str, commit_sha: str,
        evidence: str | list[Any] | dict[str, Any], summary: str = "", actor: str = "local", now: float | None = None,
    ) -> TaskRecord:
        """Keep the latest submission per finding and commit, with an immutable audit trail."""
        check_text(finding_id, "finding_id", max_len=128, allow_whitespace=False)
        check_git_sha(commit_sha, "commit_sha")
        check_text(actor, "actor", max_len=128)
        check_text(summary, "summary", min_len=0, max_len=500)
        if isinstance(evidence, str):
            evidence = evidence.strip()
        require(isinstance(evidence, (str, list, dict)) and bool(evidence), "evidence must be non-empty")
        require(len(canonical_text(evidence)) <= 4096, "evidence exceeds 4096 encoded bytes")
        ts = time.time() if now is None else now
        entry = {
            "finding_id": finding_id, "commit_sha": commit_sha, "evidence": evidence,
            "summary": summary, "actor": actor, "set_at": ts,
        }
        with self.db.write() as conn:
            task = self.get(project_id, task_id, conn=conn)
            entries = [
                r for r in task.context.get("rework_rebuttals") or ()
                if isinstance(r, dict) and (r.get("finding_id"), r.get("commit_sha")) != (finding_id, commit_sha)
            ]
            entries.append(entry)
            updated = self.update_task_context(project_id, task_id, {"rework_rebuttals": entries[-16:]}, now=ts, conn=conn)
            self.db.append_audit(
                project_id=project_id, entity_type="task", entity_id=task_id, action="task.rework_rebuttal",
                actor=actor, reason=summary, diff=entry, now=ts, conn=conn,
            )
            return updated

    def append_task_note(
        self, project_id: str, task_id: str, *, text: str, kind: str = "note", actor: str = "local",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Append a worklog entry and its audit record in a single transaction."""
        require(isinstance(text, str) and bool(text.strip()), "text must be a non-empty string")
        kind = check_text(kind, "kind", max_len=48)
        actor = check_text(actor, "actor", max_len=128)
        ts = time.time() if now is None else now
        ref = self.cas.put_text(text) if len(text) > 512 else None
        note = {
            "note_id": uuid.uuid4().hex, "at": ts, "actor": actor, "kind": kind,
            "summary": text[:512], "cas_sha256": ref.sha256 if ref else None,
            "bytes": ref.raw_bytes if ref else len(text.encode("utf-8")),
        }
        with self.db.write() as conn:
            cur = self.get(project_id, task_id, conn=conn)
            ctx = dict(cur.context)
            if cur.state == "blocked" and ctx.get("blocked_since") is None:
                ctx["blocked_since"] = float(cur.updated_at)
            history = ctx.get("worklog")
            retained = history[-29:] if isinstance(history, list) else []
            ctx["worklog"] = [*retained, note]
            conn.execute(
                "UPDATE tasks SET context_json = ?, updated_at = ? WHERE project_id = ? AND task_id = ?",
                (canonical_text(ctx), ts, project_id, task_id),
            )
            if ref:
                self.db.pin_cas(conn, "task_note", note["note_id"], [ref.sha256], now=ts)
            self.db.append_audit(
                project_id=project_id, entity_type="task", entity_id=task_id, action="task.note",
                actor=actor, diff=note, now=ts, conn=conn,
            )
        return note

    def list_tasks(
        self,
        project_id: str,
        *,
        state: str | None = None,
        conn: Connection | None = None,
        match_labels: tuple[str, ...] = (),
        avoid_labels: tuple[str, ...] = (),
    ) -> list[TaskRecord]:
        with (self.db.read() if conn is None else nullcontext(conn)) as conn:
            if state:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE project_id = ? AND state = ? "
                    "ORDER BY priority ASC, created_at ASC",
                    (project_id, state),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE project_id = ? ORDER BY priority ASC, created_at ASC",
                    (project_id,),
                ).fetchall()
            tasks = [TaskRecord.from_row(r) for r in rows]
        if match_labels or avoid_labels:
            tasks = [t for t in tasks if _matches_label_filters(t, match_labels, avoid_labels)]
        return tasks

    def update_task_context(
        self,
        project_id: str,
        task_id: str,
        updates: dict[str, Any],
        *,
        now: float | None = None,
        conn: Connection | None = None,
    ) -> TaskRecord:
        """Atomically merge metadata keys into a task's context_json."""
        ts = time.time() if now is None else now
        with (self.db.write() if conn is None else nullcontext(conn)) as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"task not found: {project_id}/{task_id}")
            ctx = loads_strict_json(row["context_json"])
            if str(row["state"]) == "blocked" and ctx.get("blocked_since") is None and "blocked_since" not in updates:
                ctx["blocked_since"] = float(row["updated_at"])
            ctx.update(updates)
            conn.execute(
                "UPDATE tasks SET context_json = ?, updated_at = ? WHERE project_id = ? AND task_id = ?",
                (canonical_text(ctx), ts, project_id, task_id),
            )
            updated = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            return TaskRecord.from_row(updated)

    def return_done_to_acceptance(self, task: TaskRecord, *, note: str, summary: dict, conn: Connection) -> None:
        """Calibrate one confirmed completion without rescheduling other tasks."""
        ts = time.time()
        ctx = dict(task.context)
        fence = has_active_delivery_fence(ctx, now=ts)
        if fence or ctx.get("pending_split_settlement"):
            raise ConflictError(f"cannot calibrate {task.task_id} during delivery or split settlement")
        self._apply_awaiting_acceptance_context(
            ctx, summary=summary, note=note, sync_github_on_complete=None, operation_id=None, ts=ts,
        )
        ctx.pop("pending_close_after_bind", None)
        changed = conn.execute(
            "UPDATE tasks SET state='awaiting_acceptance', context_json=?, updated_at=? "
            "WHERE project_id=? AND task_id=? AND state='done' AND updated_at=?",
            (canonical_text(ctx), ts, task.project_id, task.task_id, task.updated_at),
        ).rowcount
        if not changed:
            raise ConflictError(f"task version changed: {task.task_id}")

    def transition_internal(
        self, project_id: str, task_id: str, source: str, target: str, *,
        conn: Connection | None = None, now: float | None = None,
    ) -> None:
        """Apply a state-only scheduling transition, fenced by its expected source."""
        if (source, target) not in {
            ("pending", "ready"), ("ready", "pending"), ("verifying", "claimed"),
            ("escalated", "ready"), ("escalated", "pending"),
        }:
            raise ConflictError(f"invalid internal task transition: {source} -> {target}")
        ts = time.time() if now is None else now
        with (self.db.write() if conn is None else nullcontext(conn)) as conn:
            changed = conn.execute(
                "UPDATE tasks SET state = ?, updated_at = ? WHERE project_id = ? AND task_id = ? AND state = ?",
                (target, ts, project_id, task_id, source),
            ).rowcount
            if not changed:
                raise ConflictError(f"cannot transition {project_id}/{task_id}: expected {source}")

    def _unblock_dependents(self, conn: Connection, project_id: str, ts: float) -> list[str]:
        from ..coordination import CoordinationStore
        unblocked: list[str] = []
        pending_rows = conn.execute(
            "SELECT task_id, depends_on_json, context_json, "
            "IIF(json_type(context_json,'$.dependency_resume.notify')='object', "
            "json_extract(context_json, '$.owner_gen'), NULL) AS prior_gen "
            "FROM tasks WHERE project_id=? AND state='pending' AND json_extract(context_json, '$.pending_split_settlement') IS NULL",
            (project_id,),
        ).fetchall()
        for prow in pending_rows:
            deps = tuple(loads_strict_json(prow["depends_on_json"]))
            pctx = loads_strict_json(prow["context_json"])
            if start_dependencies_satisfied(conn, project_id, deps, pctx):
                self.transition_internal(project_id, prow["task_id"], "pending", "ready", conn=conn, now=ts)
                if prow["prior_gen"] is not None:
                    CoordinationStore.notify_ready(self, conn, project_id, prow["task_id"], ts, prow["prior_gen"])
                unblocked.append(prow["task_id"])
        CoordinationStore.notify_acceptance_unblocked(conn, project_id, ts)
        return unblocked

    def _demote_unsatisfied_ready_tasks(self, conn: Connection, project_id: str, ts: float) -> list[str]:
        """Move any `ready` task with unsatisfied start dependencies back to `pending`."""
        demoted: list[str] = []
        ready_rows = conn.execute(
            "SELECT task_id, depends_on_json, context_json FROM tasks WHERE project_id = ? AND state = 'ready' "
            "AND json_extract(context_json, '$.pending_split_settlement') IS NULL "
            "AND json_extract(context_json, '$.delivery_fence') IS NULL AND json_extract(context_json, '$.merged_pending_settlement') IS NULL",
            (project_id,),
        ).fetchall()
        for rrow in ready_rows:
            deps = tuple(loads_strict_json(rrow["depends_on_json"]))
            rctx = loads_strict_json(rrow["context_json"])
            if not start_dependencies_satisfied(conn, project_id, deps, rctx):
                self.transition_internal(project_id, rrow["task_id"], "ready", "pending", conn=conn, now=ts)
                demoted.append(str(rrow["task_id"]))
        return demoted

    def sync_dependency_states(self, project_id: str, *, now: float | None = None) -> dict[str, list[str]]:
        """Reconcile `ready` <-> `pending` transitions against current upstream `done` states."""
        ts = time.time() if now is None else now
        with self.db.write() as conn:
            demoted = self._demote_unsatisfied_ready_tasks(conn, project_id, ts)
            promoted = self._unblock_dependents(conn, project_id, ts)
        return {"demoted_to_pending": demoted, "promoted_to_ready": promoted}

    @staticmethod
    def _deps_satisfied(conn: Any, project_id: str, deps: tuple[str, ...]) -> bool:
        return start_dependencies_satisfied(conn, project_id, deps)

    @staticmethod
    def _row_to_task(row: Any) -> TaskRecord:
        """Legacy working-set view used by operational SQL snapshots and release receipts."""
        return TaskRecord.from_row(row).reservation_snapshot()
