"""Project compound card, signal collection and distillation endpoints."""

from __future__ import annotations

import re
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
from ...pipeline.compound import (
    adopt_compound_proposal,
    backfill_compound_proposal_summaries,
    build_compound_distill_dossier,
    build_compound_global_overview,
    build_compound_status_view,
    collect_compound_signals,
    create_compound_curate_task,
    dismiss_compound_proposal,
    load_compound_cards,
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
        rules.append(
            f"After claiming a task, read `compound_lessons` in `{commands['context']}`. Use each lesson's "
            f"`mechanism` and `check` as guardrails before coding and verify them before `{commands['land']}`. "
            "Consult `compound_more_cards` when touching overlapping modules."
        )
    if is_compound_enabled(config):
        lang = resolve_compound_summary_language(config)
        rules.append(
            f"Compound human-readable fields (`title` and `plain_summary` on solution cards and proposals) must use "
            f"BCP-47 language `{lang}` in concise plain language without internal symbol names or mock/temp filenames; "
            "keep machine fields (`id`, `applies_to_paths`, `code_anchors`, `guard_test`, `mechanism`, `check`) exact."
        )


def attach_author_compound_lessons(
    ctx: dict[str, Any], spec: Any, task_rec: Any, *, author_view: bool, db: Any = None,
) -> None:
    """Attach bounded compound lessons to author task context only when enabled and non-empty."""
    if not author_view or not is_compound_subfeature_enabled(spec.config, "inject_author"):
        return
    projected = project_task_compound_context(
        spec,
        task_rec,
        matched_rubrics=ctx.get("matched_rubrics") or (),
        open_findings=ctx.get("open_findings") or (),
    )
    if "path_domains" in projected:
        ctx["path_domains"] = projected["path_domains"]
    mounts = projected.get("mounts", [])
    ctx["compound_mount"] = {"count": len(mounts), "message": f"本次已自动挂载 {len(mounts)} 条避坑经验卡",
                             "cards": mounts}
    if projected.get("lessons"):
        ctx["compound_lessons"] = projected["lessons"]
    if projected.get("more_cards"):
        ctx["compound_more_cards"] = projected["more_cards"]
    if db is not None and task_rec.state in ("claimed", "rework"):
        try:
            # Preserve the original display schema for legacy mounts. Carry only
            # the deduplicated identifier into the existing telemetry receipt.
            refs = {item["id"]: item["check_ref"] for item in projected["lessons"] if "check_ref" in item}
            receipt_mounts = [{**item, "check_ref": refs[item["id"]]} if item["id"] in refs else item
                              for item in mounts]
            record_compound_injection_receipt(
                db, spec.project_id, task_rec.task_id, card_ids=projected.get("matched_card_ids") or (),
                holdout=bool(projected.get("holdout")), card_versions=projected.get("card_versions"), mounts=receipt_mounts,
            )
        except Exception:
            pass  # Telemetry is best-effort on the context read path.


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
        return HttpResponse(200, build_compound_global_overview(self.db, self._visible_projects(principal)))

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
