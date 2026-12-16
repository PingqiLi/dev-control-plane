"""Project compound card, signal collection and distillation endpoints."""

from __future__ import annotations

import re
import time
from typing import Any

from ...core.errors import ConflictError, ValidationError
from ...core.projects import (
    COMPOUND_SUBFEATURES,
    is_compound_enabled,
    is_compound_subfeature_enabled,
    resolve_compound_config,
    resolve_compound_summary_language,
)
from ...core.schema import check_exact_keys, loads_strict_json, require
from ...core.tasks import TERMINAL_TASK_STATES
from ...core.tasks.models import TaskRecord, get_task_spec_rev
from ...core.tasks.path_inputs import PathEvidence
from ...pipeline.compound import (
    adopt_compound_proposal,
    backfill_compound_proposal_summaries,
    build_compound_distill_dossier,
    build_compound_global_overview,
    build_compound_status_view,
    build_rework_compound_prompt,
    build_solution_catalog,
    collect_compound_signals,
    create_compound_curate_task,
    dismiss_compound_proposal,
    load_compound_cards,
    load_task_receipts,
    preview_compound_match,
    scan_compound_card_drift,
    project_task_compound_context,
    record_compound_distill_run,
    record_compound_injection_receipt,
)
from .base import HttpResponse


def list_audit_page(db: Any, pid: str, query: dict[str, str]) -> dict[str, Any]:
    """Return legacy descending audit response, or ascending cursor page when after_seq is set."""
    filters = {key: query.get(key) or None for key in ("entity_type", "entity_id", "action")}
    raw_limit = query.get("limit", "50")
    raw_cursor = query.get("after_seq")
    if not raw_cursor:
        return {"audit": db.list_audit(pid, limit=int(raw_limit), **filters)}
    if not re.fullmatch(r"[+-]?[0-9]+", raw_cursor):
        raise ValidationError("after_seq must be a non-negative integer")
    after_seq = int(raw_cursor)
    if after_seq < 0:
        raise ValidationError("after_seq must be a non-negative integer")
    if not re.fullmatch(r"[+-]?[0-9]+", raw_limit):
        raise ValidationError("limit must be an integer")
    eff_limit = max(1, min(int(raw_limit), 500))
    rows = db.list_audit(
        pid, after_seq=min(after_seq, 2**63 - 1), limit=min(eff_limit + 1, 500), **filters,
    )
    entries = rows[:eff_limit]
    has_more = len(rows) > eff_limit
    if eff_limit == 500 and len(rows) == 500:
        has_more = bool(db.list_audit(pid, after_seq=rows[-1]["audit_id"], limit=1, **filters))
    return {
        "audit": entries,
        "after_seq": after_seq,
        "has_more": has_more,
        "next_after_seq": entries[-1]["audit_id"] if entries else after_seq,
    }


def append_compound_guide_rule(rules: list[str], config: dict[str, Any], commands: dict[str, str]) -> None:
    if is_compound_subfeature_enabled(config, "inject_author"):
        solutions_dir = resolve_compound_config(config)["solutions_dir"]
        rules.append(
            f"After claiming a task, read `compound_lessons` and scan `compound_mount.catalog` in `{commands['context']}` "
            f"(even if `paths` is empty or unmatched). Use each lesson's `mechanism` and `check` as guardrails before "
            f"coding and verify them before `{commands['land']}`. Consult `compound_more_cards` and relevant cards in "
            f"`{solutions_dir}/` when touching overlapping modules. On rework after review rejection, add regression "
            f"tests for fixed major/blocker findings in the same commit; for reusable cross-module contract pitfalls or "
            f">=2 rework rounds (never trivial typos), update or add a concise card under `{solutions_dir}/` in the same commit."
        )
    if is_compound_subfeature_enabled(config, "inject_review"):
        rules.append(
            "Reviewers receive the active solution catalog (`<solution_catalog>`) to check overlapping pitfalls against "
            "the actual diff while maintaining strict quote-first grounding."
        )
    if is_compound_enabled(config):
        lang = resolve_compound_summary_language(config)
        rules.append(
            f"Compound human-readable fields (`title` and `plain_summary` on solution cards and proposals) must use "
            f"BCP-47 language `{lang}` in concise plain language without internal symbol names or mock/temp filenames; "
            "keep machine fields (`id`, `applies_to_paths`, `code_anchors`, `guard_test`, `mechanism`, `check`) exact."
        )


def _author_fields(projected: dict) -> dict:
    mounts = projected.get("mounts", [])
    result = {"compound_mount": {"count": len(mounts), "message": f"本次已自动挂载 {len(mounts)} 条避坑经验卡",
                                 "cards": mounts}}
    if projected.get("lessons"):
        result["compound_lessons"] = projected["lessons"]
    if projected.get("more_cards"):
        result["compound_more_cards"] = projected["more_cards"]
    return result


def _record_presentation(db, spec, task, projected, previous, *, observation_rev=None, validate_observation=None,
                         paths=()):
    def validate(conn):
        row = conn.execute("SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                           (spec.project_id, task.task_id)).fetchone()
        if not row:
            return False
        live = TaskRecord.from_row(row)
        if (not task.claim_token or live.claim_token != task.claim_token or live.state != task.state
                or live.owner_thread != task.owner_thread or task.project_id != spec.project_id
                or live.context.get("owner_gen") != task.context.get("owner_gen")
                or get_task_spec_rev(live.context) != get_task_spec_rev(task.context)
                or (live.claim_lease_until is not None and live.claim_lease_until <= time.time())):
            return False
        return observation_rev is None or (
            validate_observation is not None and validate_observation(conn, live, observation_rev, paths) is True)

    refs = {item["id"]: item["check_ref"] for item in projected["lessons"] if "check_ref" in item}
    mounts = [{**item, "check_ref": refs[item["id"]]} if item["id"] in refs else item
              for item in projected.get("mounts", ())]
    provenance = dict(projected.get("path_evidence") or {})
    if observation_rev is not None:
        provenance.update(source="observation", observation_rev=observation_rev, verified=False)
    if mapping := projected.get("path_domains"):
        provenance["mapping_sha256"] = mapping["sha256"]
    return record_compound_injection_receipt(
        db, spec.project_id, task.task_id, card_ids=projected.get("matched_card_ids") or (),
        holdout=bool(projected.get("holdout")), card_versions=projected.get("card_versions"), mounts=mounts,
        expected_receipt=previous, session=projected.get("session"), presentation=provenance, validate=validate,
    )


def present_candidate_compound(
    db, spec, task_rec, evidence: PathEvidence, *, observation_rev=None, validate_observation=None,
    matched_rubrics=(), open_findings=(),
) -> dict:
    """Return only new checks to an authenticated active author, never on a passive report.

    Callers provide either trusted Git evidence or an atomic validation callback
    checking the observed paths and revision in the claim's transaction. Losing
    the receipt race means another response got the budget first.
    """
    if (not is_compound_subfeature_enabled(spec.config, "inject_author") or task_rec.state != "claimed"
            or not task_rec.claim_token or task_rec.project_id != spec.project_id
            or evidence.source != "candidate" or not evidence.complete or not evidence.paths):
        return {}
    if observation_rev is None:
        if not evidence.verified or not evidence.base_sha or not evidence.commit_sha:
            return {}
    elif type(observation_rev) is not int or observation_rev < 1 or validate_observation is None:
        return {}
    previous = load_task_receipts(db, spec.project_id, [task_rec.task_id]).get(task_rec.task_id, {})
    projected = project_task_compound_context(
        spec, task_rec, path_evidence=evidence, previous_receipt=previous,
        matched_rubrics=matched_rubrics, open_findings=open_findings,
    )
    if projected.get("holdout") or not projected.get("lessons"):
        return {}
    if not _record_presentation(db, spec, task_rec, projected, previous, observation_rev=observation_rev,
                                validate_observation=validate_observation, paths=evidence.paths):
        return {}
    return _author_fields(projected)


def attach_author_compound_lessons(
    ctx: dict[str, Any], spec: Any, task_rec: Any, *, author_view: bool, db: Any = None,
    path_evidence: PathEvidence | None = None, present: bool = True,
) -> None:
    """Attach a normal opening packet or a read-only candidate projection."""
    if not author_view or not is_compound_subfeature_enabled(spec.config, "inject_author"):
        return
    # Previews respect existing assignments and budget without consuming either.
    previous = None
    if db is not None and path_evidence is None and task_rec.state in ("claimed", "rework"):
        try:
            previous = load_task_receipts(db, spec.project_id, [task_rec.task_id]).get(task_rec.task_id, {})
        except Exception:
            pass  # Telemetry is best-effort on the existing context read path.
    projected = project_task_compound_context(
        spec, task_rec, matched_rubrics=ctx.get("matched_rubrics") or (),
        open_findings=ctx.get("open_findings") or (), path_evidence=path_evidence, previous_receipt=previous,
    )
    if "path_domains" in projected:
        ctx["path_domains"] = projected["path_domains"]
    author_fields = _author_fields(projected)
    if not projected.get("holdout") and task_rec.state not in TERMINAL_TASK_STATES:
        catalog = build_solution_catalog(spec)
        if catalog:
            author_fields["compound_mount"]["catalog"] = catalog
        if isinstance(ctx.get("rework_guidance"), dict):
            ctx["rework_guidance"] = {
                **ctx["rework_guidance"],
                "compound_rework_prompt": build_rework_compound_prompt(spec.config),
            }
    ctx.update(author_fields)
    if present and previous is not None and "notes" not in ctx:
        try:
            _record_presentation(db, spec, task_rec, projected, previous)
        except Exception:
            pass  # A telemetry failure must not hide the original author guidance.


def _parse_enforce_budget(body: dict[str, Any]) -> bool:
    check_exact_keys(body, set(), "compound governance", optional={"enforce_budget"})
    enforce_budget = body.get("enforce_budget", False)
    require(isinstance(enforce_budget, bool), "enforce_budget must be a boolean")
    return enforce_budget


class CompoundRouterMixin:
    db: Any
    projects: Any

    def _handle_compound_global_overview(self, params, raw_body, headers, query) -> HttpResponse:
        principal = self._authenticate(headers, "projects:read", None, allow_scoped_list=True)
        overview = build_compound_global_overview(self.db, self._visible_projects(principal))
        if self.auth is not None and "tasks:read" not in principal.scopes:
            for project in overview.get("projects") or ():
                project["open_governance_items"] = []
        return HttpResponse(200, overview)

    def _handle_compound_status(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "tasks:read", pid)
        proj = self.projects.get(pid)
        return HttpResponse(200, build_compound_status_view(self.db, proj.spec))

    def _handle_compound_cards(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "tasks:read", pid)
        proj = self.projects.get(pid)
        config = proj.spec.config
        cfg = resolve_compound_config(config)
        strict = str(query.get("strict") or "").strip().lower() in ("1", "true", "yes")
        loaded = load_compound_cards(proj.spec, require_human_summary=strict)
        result = {
            "project_id": pid,
            "enabled": is_compound_enabled(config),
            "effective": {k: is_compound_subfeature_enabled(config, k) for k in COMPOUND_SUBFEATURES},
            "summary_language": resolve_compound_summary_language(config),
            "strict": strict,
            "solutions_dir": cfg["solutions_dir"],
            "source": loaded["source"],
            "tree_oid": loaded["tree_oid"],
            "error": loaded["error"],
            "invalid_cards": loaded["invalid_cards"],
            "missing_human_summary_cards": loaded.get("missing_human_summary_cards", []),
            "cards": [
                {**card.to_dict(), "expired": card.is_expired(default_review_days=cfg["card_review_days"])}
                for card in loaded["cards"]
            ],
        }
        if query.get("paths") or strict:
            drift = scan_compound_card_drift(proj.spec, loaded["cards"])
            result["card_drift"] = drift
        if query.get("paths"):
            paths = [path.strip() for path in query["paths"].split(",") if path.strip()]
            result["query_paths"] = paths
            if mapping := loaded.get("domain_map"):
                result["path_domains"] = mapping.explain(paths)
            result["match"] = preview_compound_match(loaded, paths, config, drift)
        return HttpResponse(200, result)

    def _handle_compound_collect(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "tasks:write", pid)
        proj = self.projects.get(pid)
        return HttpResponse(200, collect_compound_signals(self.db, proj.spec, require_enabled=True))

    def _compound_adopt(self, pid, prop_id, raw_body, actor):
        enforce_budget = _parse_enforce_budget(self._parse_json(raw_body))
        return adopt_compound_proposal(self.db, self.projects.get(pid).spec, prop_id,
                                       actor=actor, enforce_budget=enforce_budget)

    def _compound_dismiss(self, pid, prop_id, raw_body, actor):
        body = check_exact_keys(self._parse_json(raw_body), set(), "compound dismiss", optional={"reason"})
        reason = body.get("reason", "")
        require(isinstance(reason, str), "reason must be a string")
        return dismiss_compound_proposal(self.db, self.projects.get(pid).spec, prop_id, reason=reason, actor=actor)

    def _compound_curate(self, pid, raw_body, actor):
        enforce_budget = _parse_enforce_budget(self._parse_json(raw_body))
        return create_compound_curate_task(self.db, self.projects.get(pid).spec,
                                           actor=actor, enforce_budget=enforce_budget)

    def _handle_compound_adopt(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        principal = self._authenticate(headers, "tasks:write", pid)
        return HttpResponse(200, self._compound_adopt(pid, params["prop_id"], raw_body, principal.name or "compound-api"))

    def _handle_compound_dismiss(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        principal = self._authenticate(headers, "tasks:write", pid)
        return HttpResponse(200, self._compound_dismiss(pid, params["prop_id"], raw_body, principal.name or "compound-api"))

    def _handle_compound_backfill_proposals(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        principal = self._authenticate(headers, "tasks:write", pid)
        body = check_exact_keys(
            loads_strict_json(raw_body), {"updates"}, "compound proposal backfill", optional={"overwrite"},
        )
        overwrite = body.get("overwrite", False)
        require(isinstance(overwrite, bool), "overwrite must be a boolean")
        proj = self.projects.get(pid)
        return HttpResponse(200, backfill_compound_proposal_summaries(
            self.db, proj.spec, body["updates"], overwrite=overwrite, actor=principal.name or "compound-api",
        ))

    def _handle_compound_curate(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        principal = self._authenticate(headers, "tasks:write", pid)
        return HttpResponse(200, self._compound_curate(pid, raw_body, principal.name or "compound-api"))

    def _handle_compound_dossier(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "tasks:read", pid)
        proj = self.projects.get(pid)
        if not is_compound_subfeature_enabled(proj.spec.config, "distill"):
            raise ConflictError("compound distill is disabled for project")
        mode = str(query.get("mode") or "auto").strip().lower()
        return HttpResponse(200, build_compound_distill_dossier(
            self.db, proj.spec, mode=mode, dry_run=query.get("dry_run") == "true",
        ))

    def _handle_compound_run(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        principal = self._authenticate(headers, "projects:write", pid)
        body = check_exact_keys(
            loads_strict_json(raw_body), {"report"}, "compound run", optional={"mode", "dossier_sha256"},
        )
        require(isinstance(body["report"], dict), "report must be a JSON object")
        for key in ("mode", "dossier_sha256"):
            require(body.get(key) is None or isinstance(body[key], str), f"{key} must be a string or null")

        proj = self.projects.get(pid)
        receipt = record_compound_distill_run(
            self.db, proj.spec, body["report"], mode=body.get("mode"),
            dossier_sha256=body.get("dossier_sha256"), actor=principal.name or "compound-cli",
        )
        return HttpResponse(200, receipt)
