"""Governance proposal lifecycle and project-scoped reporting."""
from __future__ import annotations

import re
import subprocess
import time
import uuid
from collections.abc import Sequence
from functools import cache
from pathlib import Path, PurePosixPath
from typing import Any

from dcp.core.db import StateDB
from dcp.core.errors import ConflictError, NotFoundError, ValidationError
from dcp.core.projects import (
    COMPOUND_SUBFEATURES, ProjectSpec, is_compound_subfeature_enabled,
    resolve_compound_config, resolve_compound_summary_language,
)
from dcp.core.schema import check_exact_keys, require, sha256_json
from dcp.core.tasks import TaskBoard, TaskSpec, resolve_prefix_for_labels
from dcp.pipeline.goal_catalog import resolve_goal_catalog_track_policy, resolve_task_track_label
from .backlog import archived, balance_proposals, merge_evidence
from .cadence import (
    _MERGE, _PROPOSAL, _RENEW, _RETIRE, _card_health,
    _cohort_totals, _group_evidence, _normalized_distill_report,
    collect_compound_evidence, evaluate_compound_triggers,
)
from .cards import _DAY, _iso_timestamp, _repository, _repository_files, load_compound_cards, scan_compound_card_drift
from .catalog import build_solution_catalog
from .state import (
    COMPOUND_KV_KEY, COMPOUND_KV_NAMESPACE, RUN_RECEIPTS, _is_open_governance, compute_proposal_id, load_compound_state,
    open_governance_count,
)


def collect_compound_signals(
    db: StateDB, spec: ProjectSpec, *, now: float | None = None,
    repo_dir: str | Path | None = None, require_enabled: bool = True,
) -> dict[str, Any]:
    result = collect_compound_evidence(db, spec, now=now, repo_dir=repo_dir, require_enabled=require_enabled)
    drained = None
    if require_enabled and resolve_compound_config(spec.config)["auto_create_governance_tasks"]:
        ts = result["collected_at"]
        drained = drain_pending_compound_governance(db, spec, now=ts, repo_dir=repo_dir)
        if drained:
            result["triggers"] = evaluate_compound_triggers(
                load_compound_state(db, spec.project_id)[1], spec.config, now=ts,
                open_governance_tasks=open_governance_count(db, spec.project_id),
            )
    return {**result, "auto_drained_task": drained}


def _pending_proposal(state: dict, proposal_id: str) -> dict:
    for proposal in state["pending_proposals"]:
        if proposal["proposal_id"] == proposal_id:
            if proposal["status"] != "pending":
                raise ConflictError(f"proposal already {proposal['status']}: {proposal_id}")
            return proposal
    raise NotFoundError(f"compound proposal not found: {proposal_id}")


def _mark_proposal(state: dict, proposal: dict, status: str, **details: Any) -> None:
    proposal.update(status=status, **details)
    key = f"{status}_proposal_ids"
    ids = [proposal["proposal_id"]]
    computed = compute_proposal_id(proposal)
    if computed != proposal["proposal_id"]:
        ids.append(computed)
    state[key] = (state[key] + ids)[-200:]


def _persist(db, conn, pid, version, state, action, entity_id, actor, ts, diff):
    balance_proposals(db, conn, pid, state, ts)
    new_version = db.kv_cas_put_in_tx(conn, pid, COMPOUND_KV_NAMESPACE, COMPOUND_KV_KEY, state,
                                      expected_version=version, now=ts)
    db.append_audit(project_id=pid, entity_type="compound", entity_id=entity_id, action=action,
                    actor=actor, diff=diff, now=ts, conn=conn)
    return new_version


def _governance_labels(spec: ProjectSpec, cfg: dict, *, is_docs_only: bool) -> tuple[str, ...]:
    labels = list(cfg["governance_labels"] or [])
    policy = resolve_goal_catalog_track_policy(spec.config)
    if not set(labels).intersection(policy["track_labels"].values()):
        labels.append(resolve_task_track_label("chore", spec.config))
    if is_docs_only:
        labels.extend(cfg["governance_docs_labels"] or [])
    prefixes = spec.config.get("task_display_prefixes") or []
    if (prefixes or policy["require_category_label"]) and not resolve_prefix_for_labels(labels, prefixes):
        raise ValidationError("configure config.compound.governance_labels with a valid project category label "
                              "before creating governance tasks")
    return tuple(dict.fromkeys([*labels, "compound:governance"]))


def _create_task(
    db: StateDB, spec: ProjectSpec, version: int, state: dict, *, title: str, description: str,
    paths: Sequence[str], acceptance: Sequence[str], context: dict, proposals: Sequence[dict],
    is_docs_only: bool, enforce_budget: bool, actor: str, ts: float, receipt: dict,
) -> dict:
    cfg = resolve_compound_config(spec.config)
    board = TaskBoard(db)
    # Stage cold task text before acquiring the database write lock, as add_task does.
    prepared = board.prepare_task(TaskSpec(
        title=title, labels=_governance_labels(spec, cfg, is_docs_only=is_docs_only), priority=cfg["governance_priority"],
        owned_paths=tuple(paths), acceptance=tuple(acceptance), description=description,
        context={"compound_governance": True, **context},
    ))
    with db.write() as conn:
        if enforce_budget and open_governance_count(db, spec.project_id) >= cfg["max_open_governance_tasks"]:
            raise ConflictError("open compound governance task budget exhausted")
        task = board.insert_prepared_task(conn, spec.project_id, prepared, prefix_rules=spec.config.get("task_display_prefixes"),
                                          actor=actor, ts=ts)
        for proposal in proposals:
            _mark_proposal(state, proposal, "adopted", adopted_task_id=task.task_id)
        if context["kind"] == "curate":
            state.update(last_curate_task_id=task.task_id, last_curate_at=ts)
            action, entity = "curate_task_created", task.task_id
        else:
            action, entity = "proposal_adopted", context["proposal_id"]
        receipt = {**receipt, "task_id": task.task_id}
        _persist(db, conn, spec.project_id, version, state, action, entity, actor, ts, receipt)
    return {**receipt, "task": task.to_dict()}


def card_acceptance_criteria(config: dict[str, Any] | None = None) -> str:
    lang = resolve_compound_summary_language(config)
    return (
        f"Each added or renewed Markdown card has valid frontmatter with id, status, title, plain_summary "
        f"(written in BCP-47 language '{lang}' as 1–2 plain-language sentences without internal symbol names "
        f"or temporary/mock filenames), mechanism, check, narrow applies_to_paths and an ISO verified_at date."
    )


_CARD_AC = card_acceptance_criteria(None)
_LOAD_AC = (
    "Run load_compound_cards(..., require_human_summary=True) (or `dcp compound cards --strict`) "
    "against the updated repository and verify all changed cards parse without errors."
)


def _existing_solution(cards, proposal):
    """Reuse only unambiguous, equivalent checks. A generated ID cannot choose a write path."""
    def normalized(value):
        return " ".join(value.casefold().split())

    matches = [card for card in cards if card.status == "active"
               and normalized(card.mechanism) == normalized(proposal["mechanism"])
               and normalized(card.check) == normalized(proposal["check"])]
    return matches[0] if len(matches) == 1 else None


def _proposal_description(p: dict) -> str:
    plain = (p.get("plain_summary") or "").strip()
    plain_line = f"Plain summary: {plain}\n" if plain else ""
    return (f"{p['title']}\n{plain_line}Mechanism: {p['mechanism']}\nCheck: {p['check']}\n"
            f"Applies to: {', '.join(p['target_paths'])}\nEvidence: {', '.join(p['evidence_tasks'])}\n"
            f"Rationale: {p['rationale']}")


def _guard_test_guidance(cfg: dict) -> str:
    guidance = ("Extend the existing test locations in target_paths, following the repository's package or domain "
                "test layout. Avoid unrelated top-level test files. Reuse existing fixtures and assert observable "
                "contracts or outcomes instead of private internals. Verify the repository's test runner or CI "
                "selector discovers and executes the tests.")
    if path := cfg.get("test_conventions_path"):
        guidance += f" Follow repository test conventions in `{path}`."
    return guidance


def _guard_test_acceptance(checks: Sequence[str], cfg: dict) -> list[str]:
    path = cfg.get("test_conventions_path")
    reference = f" in `{path}`" if path else ""
    location = ("Verify the regression test resides in the appropriate project test path, follows repository "
                f"test conventions{reference}, and is executed by the test runner or CI selector.")
    return [*checks, "Demonstrate the regression check detects the original failure and passes after the fix.", location]


def _target_path_key(proposal: dict) -> tuple[str, ...]:
    return tuple(sorted(PurePosixPath(p).as_posix() for p in (proposal.get("target_paths") or ())))


def _coalesce_guard_test_proposals(pending: Sequence[dict], primary: dict, *, limit: int = 4) -> list[dict]:
    if primary["kind"] != "guard_test":
        return [primary]
    bundle = [primary]
    target = _target_path_key(primary)
    for p in pending:
        if len(bundle) >= limit:
            break
        if (p["status"] == "pending" and p["kind"] == "guard_test"
                and p["proposal_id"] != primary["proposal_id"] and _target_path_key(p) == target):
            bundle.append(p)
    return bundle


def _adopt_proposals(
    db: StateDB, spec: ProjectSpec, version: int, state: dict, proposals: Sequence[dict], *,
    actor: str, enforce_budget: bool, ts: float,
) -> dict:
    cfg = resolve_compound_config(spec.config)
    proposal = proposals[0]
    proposal_id = proposal["proposal_id"]
    title = proposal["title"]
    docs = proposal["kind"] == "solution_card"
    description = _proposal_description(proposal)
    context = {"proposal_id": proposal_id, "kind": proposal["kind"]}
    receipt = dict(context)
    if docs:
        directory = cfg["solutions_dir"]
        existing = _existing_solution(load_compound_cards(spec)["cards"], proposal)
        paths = [existing.rel_path if existing else f"{directory}/{proposal_id}.md"]
        if existing:
            description += f"\nUpdate evidence on {existing.card_id} at {existing.rel_path}. Keep the existing ID."
        lang = resolve_compound_summary_language(spec.config)
        description += (
            f"\n\nHuman-readable frontmatter language (BCP-47): `{lang}`. "
            "Populate frontmatter `title` and `plain_summary` in this language while keeping machine fields exact."
        )
        acceptance = [card_acceptance_criteria(spec.config), _LOAD_AC, proposal["check"]]
    else:
        paths = proposal["target_paths"]
        if len(proposals) > 1:
            suffix = f" ({len(proposals)} same-file regression checks)"
            title = title[:160 - len(suffix)].rstrip() + suffix
            paths = list(dict.fromkeys(path for p in proposals for path in p["target_paths"]))
            description = "\n\n".join(f"## Check {i}\n{_proposal_description(p)}" for i, p in enumerate(proposals, 1))
            ids = [p["proposal_id"] for p in proposals]
            context["proposal_ids"] = ids
            receipt["bundled_proposal_ids"] = ids
        require(bool(paths), "governance proposal requires at least one target path")
        description += "\n\n" + _guard_test_guidance(cfg)
        acceptance = _guard_test_acceptance([p["check"] for p in proposals], cfg)
    return _create_task(db, spec, version, state, title=title, description=description, paths=paths,
                        acceptance=acceptance, context=context, proposals=proposals, is_docs_only=docs,
                        enforce_budget=enforce_budget, actor=actor, ts=ts, receipt=receipt)


def adopt_compound_proposal(
    db: StateDB, spec: ProjectSpec, proposal_id: str, *, actor: str = "operator",
    enforce_budget: bool = False, now: float | None = None,
) -> dict[str, Any]:
    ts = time.time() if now is None else now
    version, state = load_compound_state(db, spec.project_id)
    proposal = _pending_proposal(state, proposal_id)
    return _adopt_proposals(db, spec, version, state, [proposal], actor=actor, enforce_budget=enforce_budget, ts=ts)


def dismiss_compound_proposal(
    db: StateDB, spec: ProjectSpec, proposal_id: str, *, reason: str = "", actor: str = "operator",
    now: float | None = None,
) -> dict[str, Any]:
    ts = time.time() if now is None else now
    with db.write() as conn:
        version, state = load_compound_state(db, spec.project_id)
        proposal = _pending_proposal(state, proposal_id)
        _, receipt = _dismiss_in_tx(db, conn, spec.project_id, version, state, proposal, reason[:300], actor, ts)
    return receipt


def backfill_compound_proposal_summaries(
    db: StateDB, spec: ProjectSpec, updates: Sequence[dict[str, Any]], *,
    overwrite: bool = False, actor: str = "operator", now: float | None = None,
) -> dict[str, Any]:
    """Backfill human-readable plain_summary (and optional title) on stored pending proposals."""
    require(isinstance(updates, list) and 1 <= len(updates) <= 50, "updates must be a list of 1..50 items")
    require(isinstance(overwrite, bool), "overwrite must be a boolean")
    normalized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, raw in enumerate(updates):
        item = check_exact_keys(raw, {"proposal_id", "plain_summary"}, f"updates[{idx}]", optional={"title"})
        pid_val = item["proposal_id"]
        plain_val = item["plain_summary"]
        require(isinstance(pid_val, str) and bool(pid_val.strip()), f"updates[{idx}].proposal_id must be non-empty")
        require(isinstance(plain_val, str) and bool(plain_val.strip()),
                f"updates[{idx}].plain_summary must be a non-empty string")
        plain = plain_val.strip()
        require(len(plain) <= 400, f"updates[{idx}].plain_summary exceeds 400 characters")
        pid_key = pid_val.strip()
        require(pid_key not in seen_ids, f"duplicate proposal_id in backfill batch: {pid_key}")
        seen_ids.add(pid_key)
        entry: dict[str, Any] = {"proposal_id": pid_key, "plain_summary": plain}
        if "title" in item and item["title"] is not None:
            title_val = item["title"]
            require(isinstance(title_val, str) and bool(title_val.strip()),
                    f"updates[{idx}].title must be a non-empty string")
            title = title_val.strip()
            require(len(title) <= 200, f"updates[{idx}].title exceeds 200 characters")
            entry["title"] = title
        normalized.append(entry)

    ts = time.time() if now is None else now
    updated: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    with db.write() as conn:
        version, state = load_compound_state(db, spec.project_id)
        by_id = {p["proposal_id"]: p for p in state["pending_proposals"]}
        for entry in normalized:
            if entry["proposal_id"] not in by_id:
                raise NotFoundError(f"compound proposal not found: {entry['proposal_id']}")
        for entry in normalized:
            prop = by_id[entry["proposal_id"]]
            status = prop.get("status", "pending")
            if status != "pending":
                skipped.append({"proposal_id": entry["proposal_id"], "reason": f"status_{status}"})
                continue
            existing_plain = (prop.get("plain_summary") or "").strip()
            if existing_plain and not overwrite:
                skipped.append({"proposal_id": entry["proposal_id"], "reason": "already_has_plain_summary"})
                continue
            prop["plain_summary"] = entry["plain_summary"]
            rec: dict[str, Any] = {"proposal_id": entry["proposal_id"], "plain_summary": entry["plain_summary"]}
            if "title" in entry:
                prop["title"] = entry["title"]
                rec["title"] = entry["title"]
            updated.append(rec)
        if updated:
            entity_id = updated[0]["proposal_id"] if len(updated) == 1 else f"batch:{len(updated)}"
            _persist(
                db, conn, spec.project_id, version, state, "proposal_summaries_backfilled", entity_id,
                actor, ts, {"updated_ids": [u["proposal_id"] for u in updated],
                            "updated_count": len(updated), "overwrite": overwrite},
            )
    return {"project_id": spec.project_id, "updated_count": len(updated), "updated": updated, "skipped": skipped}


def _dismiss_in_tx(db, conn, pid, version, state, proposal, reason, actor, ts):
    proposal_id = proposal["proposal_id"]
    _mark_proposal(state, proposal, "dismissed", dismissed_reason=reason)
    receipt = {"proposal_id": proposal_id, "status": "dismissed", "reason": reason}
    version = _persist(db, conn, pid, version, state, "proposal_dismissed", proposal_id, actor, ts, receipt)
    return version, receipt


def _curation_items(state: dict, spec: ProjectSpec, repo_dir: str | Path | None, ts: float,
                    *, preferred_ids: set[str] | None = None) -> dict:
    cfg = resolve_compound_config(spec.config)
    loaded = load_compound_cards(spec, repo_dir=repo_dir, now=ts)
    drift = state["card_drift"]
    if not loaded["error"]:
        scanned = scan_compound_card_drift(spec, loaded["cards"], repo_dir=repo_dir)
        if not scanned["error"]:
            drift = scanned
    latest = state["recent_runs"][-1] if state["recent_runs"] else {}
    health = state["card_health"] if loaded["error"] else _card_health(loaded, ts, cfg["card_review_days"])
    cards = [p for p in state["pending_proposals"] if p["kind"] == "solution_card" and p["status"] == "pending"]
    if preferred_ids:
        cards.sort(key=lambda p: p["proposal_id"] not in preferred_ids)
    return {
        "solution_cards": [
            {**p, "update_path": match.rel_path} if (match := _existing_solution(loaded["cards"], p)) else p
            for p in cards[:4]
        ],
        "merge_candidates": latest.get("merge_candidates", []),
        "retire_candidates": latest.get("retire_candidates", []),
        "renew_candidates": latest.get("renew_candidates", []),
        "expired_card_ids": health.get("expired_card_ids", []),
        "broken_anchor_cards": drift.get("broken_anchor_cards", []),
        "invalid_cards": health.get("invalid_cards", loaded["invalid_cards"]),
    }


def _curation_description(items: dict) -> str:
    sections = {
        "Add": [_proposal_description(p) for p in items["solution_cards"] if not p.get("update_path")],
        "Update evidence": [f"Keep the existing ID at {p['update_path']}. " + _proposal_description(p)
                            for p in items["solution_cards"] if p.get("update_path")],
        "Merge": [f"{', '.join(m['source_card_ids'])} into {m['target_card_id']} at {m['target_path']}. "
                  f"{m['reason']} Mechanism: {m['mechanism']}. Check: {m['check']}" for m in items["merge_candidates"]],
        "Retire": [f"{r['card_id']} → {r['recommended_status']}. {r['reason']}"
                   + (f" Superseded by {r['superseded_by']}." if r.get("superseded_by") else "")
                   for r in items["retire_candidates"]],
        "Renew": [f"{r['card_id']}: {r['reason']}" for r in items["renew_candidates"]]
                 + [f"Recheck expired card {cid}." for cid in items["expired_card_ids"]],
        "Fix Broken Anchors": [
            f"{b['card_id']} ({b['rel_path']}): " + ", ".join(
                f"{label}: {value}" for label, values in (
                    ("missing path", b["missing_paths"]), ("missing guard_test", [b["missing_guard_test"]]),
                    ("missing anchor file", b.get("missing_anchor_files", [])),
                    ("missing symbol", b.get("missing_symbols", b.get("missing_code_anchors", []))),
                ) for value in values if value)
            for b in items["broken_anchor_cards"]],
        "Repair Invalid Cards": [f"{item['path']}: {', '.join(item['errors'])}" for item in items["invalid_cards"]],
    }
    lines = ["Update the solution cards listed below and verify each change against repository evidence.",
             "Before adding, compare the failure mechanism and check to existing cards. "
             "Update equivalent evidence in place. Keep unrelated checks separate even on the same path."]
    for title, checks in sections.items():
        lines.append(f"\n## {title}")
        lines.extend(f"- [ ] {check}" for check in checks)
    return "\n".join(lines)


def create_compound_curate_task(
    db: StateDB, spec: ProjectSpec, *, actor: str = "operator", enforce_budget: bool = True,
    now: float | None = None, repo_dir: str | Path | None = None,
) -> dict[str, Any]:
    ts = time.time() if now is None else now
    version, state = load_compound_state(db, spec.project_id)
    items = _curation_items(state, spec, repo_dir, ts)
    if not any(items.values()):
        raise ConflictError("no actionable compound curation items")
    return _submit_curation(db, spec, version, state, items, enforce_budget=enforce_budget, actor=actor, ts=ts)


def _submit_curation(db, spec, version, state, items, *, enforce_budget, actor, ts):
    directory = resolve_compound_config(spec.config)["solutions_dir"]
    lang = resolve_compound_summary_language(spec.config)
    desc = (
        _curation_description(items)
        + f"\n\nHuman-readable frontmatter language (BCP-47): `{lang}`. "
        "Ensure every added or renewed card includes concise `title` and `plain_summary` in this language."
    )
    return _create_task(db, spec, version, state, title="Curate compound solution cards",
                        description=desc, paths=[f"{directory}/"],
                        acceptance=[card_acceptance_criteria(spec.config), _LOAD_AC,
                                    "Verify repaired anchors and guard tests exist."],
                        context={"kind": "curate"},
                        proposals=[_pending_proposal(state, p["proposal_id"]) for p in items["solution_cards"]],
                        is_docs_only=True,
                        enforce_budget=enforce_budget, actor=actor, ts=ts,
                        receipt={"bundled_counts": {k: len(v) for k, v in items.items()}})


def _pending_by_age(state: dict) -> list[dict]:
    # Older stored proposals may predate recorded_at. Preserve queue order for ties.
    return sorted((p for p in state["pending_proposals"] if p["status"] == "pending"),
                  key=lambda p: p.get("recorded_at") or 0)


def _removed_targets(spec: ProjectSpec, repo_dir: str | Path | None, pending: Sequence[dict]) -> list[dict]:
    if not pending:
        return []
    try:
        _, files = _repository_files(_repository(spec, repo_dir))
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError, TypeError):
        return []

    @cache
    def dir_exists(directory: str) -> bool:
        return any(name.startswith(directory + "/") for name in files)

    def alive(path: str, kind: str) -> bool:
        target = PurePosixPath(path)
        path = target.as_posix()
        if path in files or dir_exists(path):
            return True
        parent = target.parent.as_posix()
        if kind == "solution_card" or parent == ".":
            return False
        new_test = target.name.startswith("test_") or re.search(r"(_test\.[^.]+|\.(?:test|spec)\.[^.]+)$", target.name)
        return bool(new_test) and dir_exists(parent)

    return [p for p in pending if not any(alive(path, p["kind"]) for path in (p.get("target_paths") or ()))]


def _dismiss_removed_targets(db, spec, repo_dir, version, state, pending, actor, ts):
    stale = _removed_targets(spec, repo_dir, pending)
    if stale:
        with db.write() as conn:
            for proposal in stale:
                version, _ = _dismiss_in_tx(db, conn, spec.project_id, version, state, proposal,
                                            "target_removed_at_head", actor, ts)
    return version


def drain_pending_compound_governance(
    db: StateDB, spec: ProjectSpec, *, actor: str = "compound-auto", now: float | None = None,
    repo_dir: str | Path | None = None,
) -> dict[str, Any] | None:
    ts = time.time() if now is None else now
    try:
        cfg = resolve_compound_config(spec.config)
        if not (cfg["enabled"] and cfg["auto_create_governance_tasks"]):
            return None
        version, state = load_compound_state(db, spec.project_id)
        pending = _pending_by_age(state)
        while pending:
            prev_ver = version
            version = _dismiss_removed_targets(db, spec, repo_dir, version, state, pending, actor, ts)
            pending = _pending_by_age(state)
            if version == prev_ver:
                break
        pending = [
            p for p in pending
            if p["status"] == "pending" and (cfg["allow_guard_test_proposals"] or p.get("kind") != "guard_test")
        ]
        if not pending:
            return None
        if open_governance_count(db, spec.project_id) >= cfg["max_open_governance_tasks"]:
            return None
        if any(p["kind"] == "solution_card" and p.get("recorded_at") == pending[0].get("recorded_at") for p in pending):
            items = _curation_items(state, spec, repo_dir, ts)
            created = _submit_curation(db, spec, version, state, items, enforce_budget=True, actor=actor, ts=ts)
            return {"task_id": created["task_id"], "kind": "curate"}
        bundle = _coalesce_guard_test_proposals(pending, pending[0])
        created = _adopt_proposals(db, spec, version, state, bundle, actor=actor, enforce_budget=True, ts=ts)
        return {k: v for k, v in created.items() if k != "task"}
    except (ValidationError, ConflictError, NotFoundError):
        return None


def _consume_batch(state: dict, batch: dict, refs: set[str], withheld: set[str]) -> list[str]:
    pending = state["pending_evidence"]
    distilled = []
    for root, fingerprint in batch["families"].items():
        family = pending.get(root)
        shown = set(batch["cases"][root])
        if family is None or sha256_json(family) != fingerprint:
            continue
        if withheld.intersection(shown) or (batch["mode"] == "fast" and not refs.intersection(shown)):
            continue
        unseen = set(family["task_ids"]) - shown
        if "pattern" in family or not unseen:
            del pending[root]
            distilled.append(root)
        elif "members" in family:
            remaining = {tid: family["members"][tid] for tid in unseen}
            pending.update(_group_evidence(remaining, dict.fromkeys(unseen, root)))
    for mode in ("fast", "slow") if batch["mode"] == "slow" else ("fast",):
        key = f"done_task_ids_since_{mode}"
        state[key] = sorted(set(state[key]).difference(batch[key]))
    return distilled


def record_compound_distill_run(
    db: StateDB, spec: ProjectSpec, report: dict[str, Any], *, mode: str | None = None,
    dossier_sha256: str | None = None, actor: str = "compound-cli", now: float | None = None,
    repo_dir: str | Path | None = None,
) -> dict[str, Any]:
    if not is_compound_subfeature_enabled(spec.config, "distill"):
        raise ConflictError("compound distill is disabled for project")
    report = _normalized_distill_report(report)
    run_mode = report["mode"] if mode is None else mode
    require(run_mode in ("fast", "slow"), "invalid compound distillation mode")
    ts = time.time() if now is None else now
    pid = spec.project_id
    cfg = resolve_compound_config(spec.config)
    digest = dossier_sha256 or report.get("dossier_sha256")
    require(mode is None or mode == report["mode"], "report mode differs from submitted mode")
    require(not dossier_sha256 or report.get("dossier_sha256") in (None, digest), "dossier_sha256 mismatch")
    require(bool(digest) or (run_mode == "fast" and not report["proposals"]), "a frozen dossier_sha256 is required")
    run_id = digest or uuid.uuid4().hex
    report_sha = sha256_json({**report, "dossier_sha256": digest})
    with db.write() as conn:
        batch = None
        if digest:
            saved = db.kv_get_in_tx(conn, pid, RUN_RECEIPTS, digest)
            if saved:
                previous = saved[1]
                if previous["report_sha256"] != report_sha:
                    raise ConflictError("a different report was already recorded for this dossier_sha256")
                return previous
            batches = db.kv_get_in_tx(conn, pid, COMPOUND_KV_NAMESPACE, "batches")
            batch = next((b for b in batches[1] if b["digest"] == digest), None) if batches else None
            require(batch is not None and batch["mode"] == run_mode, "unknown, expired or mismatched dossier_sha256")
            shown = {tid for ids in batch["cases"].values() for tid in ids}
            for proposal in report["proposals"]:
                refs = proposal["evidence_tasks"]
                require(bool(refs) and shown.issuperset(refs), "evidence_tasks must cite tasks shown in this dossier")
        version, state = load_compound_state(db, pid)
        open_count = open_governance_count(db, pid)
        remaining = max(0, cfg["max_open_governance_tasks"] - open_count)
        accepted_proposals: list[dict[str, Any]] = []
        suppressed_proposals: list[dict[str, Any]] = []
        min_ev = cfg["min_evidence_tasks_for_proposal"]
        withheld = set()
        roots = (batch or {}).get("member_roots") or {
            tid: root for root, tids in (batch or {}).get("cases", {}).items()
            if not root.startswith("history/") for tid in tids}
        for proposal in report["proposals"]:
            if not cfg["allow_guard_test_proposals"] and proposal["kind"] == "guard_test":
                suppressed_proposals.append({
                    "kind": proposal["kind"], "title": proposal["title"][:120], "reason": "guard_test_disabled",
                })
                continue
            distinct_ev = {str(t).strip() for t in (proposal.get("evidence_tasks") or ()) if str(t).strip()}
            if len({roots.get(tid, tid) for tid in distinct_ev}) < min_ev:
                withheld.update(distinct_ev)
                suppressed_proposals.append({
                    "kind": proposal["kind"], "title": proposal["title"][:120],
                    "reason": "insufficient_evidence_tasks",
                })
                continue
            candidate = merge_evidence([*state["pending_proposals"], *accepted_proposals], proposal,
                                       batch.get("member_mechanisms", {}))
            if candidate not in accepted_proposals:
                accepted_proposals.append(candidate)
        receipt = {
            "run_id": run_id, "mode": run_mode, "recorded_at": ts, "proposals_count": len(accepted_proposals),
            "retire_candidates_count": len(report["retire_candidates"]), "open_governance_tasks": open_count,
            "max_open_governance_tasks": cfg["max_open_governance_tasks"], "governance_budget_remaining": remaining,
            "dossier_sha256": digest, "report_sha256": report_sha, "auto_created_task": None,
        }
        if suppressed_proposals:
            receipt["suppressed_proposals_count"] = len(suppressed_proposals)
            receipt["suppressed_proposals"] = suppressed_proposals[:8]
        refs = {tid for proposal in accepted_proposals for tid in proposal["evidence_tasks"]}
        if batch and min_ev > 1:
            # A compliant distiller can decline to propose anything for an
            # isolated failure. Preserve its evidence for the next recurrence.
            withheld.update(batch.get("member_mechanisms", {}))
        distilled = _consume_batch(state, batch, refs, withheld - refs) if batch else []
        if run_mode == "fast":
            state["fast_run_timestamps"] = [t for t in state["fast_run_timestamps"] if t >= ts - _DAY] + [ts]
        state["distilled_family_ids"] = sorted(set(state["distilled_family_ids"]).union(distilled))
        state[f"last_{run_mode}_run_at"] = ts
        state["recent_runs"] = (state["recent_runs"] + [
            {**receipt, "summary": report["summary"][:300], "no_action_reason": (report.get("no_action_reason") or "")[:300],
             "merge_candidates": report["merge_candidates"], "renew_candidates": report["renew_candidates"],
             "retire_candidates": report["retire_candidates"], "governance_budget_available": remaining > 0}
        ])[-12:]
        seen = set(state["adopted_proposal_ids"] + state["dismissed_proposal_ids"])
        for p in state["pending_proposals"]:
            seen.add(p["proposal_id"])
            seen.add(compute_proposal_id(p))
        for proposal in accepted_proposals:
            computed_id = compute_proposal_id(proposal)
            proposal_id = proposal.get("proposal_id") or computed_id
            if proposal_id not in seen and computed_id not in seen and not archived(db, conn, pid, proposal_id):
                state["pending_proposals"].append({**proposal, "proposal_id": proposal_id, "status": "pending",
                                                   "adopted_task_id": None, "dismissed_reason": None, "run_id": run_id,
                                                   "recorded_at": ts, "governance_budget_available": remaining > 0})
                seen.add(proposal_id)
                seen.add(computed_id)
        version = _persist(db, conn, pid, version, state, "distill_recorded", run_id, actor, ts, receipt)
        if digest:
            db.kv_cas_put_in_tx(conn, pid, RUN_RECEIPTS, digest, receipt, expected_version=0, now=ts)
            db.kv_cas_put_in_tx(conn, pid, COMPOUND_KV_NAMESPACE, "batches",
                                [b for b in batches[1] if b["digest"] != digest], now=ts)

    if cfg["auto_create_governance_tasks"] and remaining:
        run_ids = {p.get("proposal_id") or compute_proposal_id(p) for p in accepted_proposals}
        queued = [p for p in _pending_by_age(state) if p.get("run_id") != run_id]
        try:
            version = _dismiss_removed_targets(db, spec, repo_dir, version, state, queued, actor, ts)
            candidates = [
                p for p in state["pending_proposals"]
                if p["status"] == "pending" and p["proposal_id"] in run_ids
                and (cfg["allow_guard_test_proposals"] or p.get("kind") != "guard_test")
            ]
            items = _curation_items(state, spec, repo_dir, ts, preferred_ids=run_ids)
            routine_hygiene_due = any(items[k] for k in ("retire_candidates", "renew_candidates", "expired_card_ids"))
            if not run_ids and not routine_hygiene_due:
                candidates = [
                    p for p in _pending_by_age(state)
                    if cfg["allow_guard_test_proposals"] or p.get("kind") != "guard_test"
                ]
            urgent_docs_due = any(items[k] for k in ("broken_anchor_cards", "invalid_cards", "merge_candidates")) or any(
                p["kind"] == "solution_card" for p in candidates)
            if urgent_docs_due or (routine_hygiene_due and not candidates):
                created = _submit_curation(db, spec, version, state, items, enforce_budget=True, actor=actor, ts=ts)
                receipt["auto_created_task"] = {"task_id": created["task_id"], "kind": "curate"}
            elif candidates:
                bundle = _coalesce_guard_test_proposals(_pending_by_age(state), candidates[0])
                created = _adopt_proposals(db, spec, version, state, bundle, actor=actor, enforce_budget=True, ts=ts)
                if len(bundle) == 1:
                    receipt["auto_created_task"] = {"task_id": created["task_id"], "kind": created["kind"]}
                else:
                    receipt["auto_created_task"] = {k: v for k, v in created.items() if k != "task"}
        except (ValidationError, ConflictError, NotFoundError) as exc:
            receipt["auto_governance_skipped_reason"] = str(exc)
        if receipt["auto_created_task"] or "auto_governance_skipped_reason" in receipt:
            # The run was committed before task creation. Record its outcome against
            # that run, even if another collection or distillation has since completed.
            outcome = {k: receipt[k] for k in ("auto_created_task", "auto_governance_skipped_reason") if k in receipt}
            with db.write() as conn:
                current_version, current = load_compound_state(db, pid)
                for run in current["recent_runs"]:
                    if run["run_id"] == run_id:
                        run.update(outcome)
                        break
                _persist(db, conn, pid, current_version, current, "auto_governance_result", run_id, actor, ts, outcome)
                if digest:
                    db.kv_cas_put_in_tx(conn, pid, RUN_RECEIPTS, digest, receipt, expected_version=1, now=ts)
    return receipt


def _governance_item(task):
    item = {"task_id": task.task_id, "title": task.title[:120], "state": task.state,
            "kind": task.context.get("kind") or "", "depends_on": list(task.depends_on[:5]),
            "blocked_reason": (task.blocked_reason or "")[:120] or None}
    context = {}
    if task.context.get("block_kind") == "parked":
        context["block_kind"] = "parked"
    if task.context.get("consolidated_into"):
        context["consolidated_into"] = task.context["consolidated_into"]
    if task.state == "awaiting_acceptance":
        context["labels"] = task.context.get("labels", [])
        if isinstance(task.context.get("evidence_wait"), dict) and task.context["evidence_wait"]:
            item["waiting_for_evidence"] = True
    if context:
        item["context"] = context
    return item


def build_compound_status_view(
    db: StateDB, spec: ProjectSpec, *, now: float | None = None, repo_dir: str | Path | None = None,
    include_cards: bool = False,
) -> dict[str, Any]:
    ts = time.time() if now is None else now
    cfg = resolve_compound_config(spec.config)
    _, state = load_compound_state(db, spec.project_id)
    index = {"cards": [], "invalid_cards": [], "catalog": []}
    if cfg["enabled"] or (include_cards and (state["last_collect_at"] is not None or state["recent_runs"])):
        loaded = load_compound_cards(spec, repo_dir=repo_dir, now=ts)
        days = cfg["card_review_days"]
        if not loaded["error"]:
            state["card_drift"] = scan_compound_card_drift(spec, loaded["cards"], repo_dir=repo_dir)
        state["card_health"] = _card_health(loaded, ts, days)
        state["card_health"]["broken_anchor_count"] = state["card_drift"].get("broken_anchor_count", 0)
        if include_cards:
            index = {
                "cards": [{**card.to_dict(), "project_id": spec.project_id,
                           "expired": card.is_expired(ts, default_review_days=days)} for card in loaded["cards"]],
                "invalid_cards": loaded["invalid_cards"],
                "missing_human_summary_cards": loaded.get("missing_human_summary_cards", []),
                "catalog": build_solution_catalog(spec, repo_dir=repo_dir, now=ts) if cfg["enabled"] else [],
            }
    tasks = TaskBoard(db).list_tasks(spec.project_id)
    task_map = {t.task_id: t for t in tasks}
    open_tasks = sorted(filter(_is_open_governance, tasks), key=lambda t: (t.created_at, t.task_id))
    return {
        "project_id": spec.project_id, "enabled": cfg["enabled"], "config": cfg,
        "summary_language": resolve_compound_summary_language(spec.config),
        "effective": {key: cfg["enabled"] and cfg[key] for key in COMPOUND_SUBFEATURES},
        **(index if include_cards else {}),
        "triggers": evaluate_compound_triggers(state, spec.config, now=ts, open_governance_tasks=len(open_tasks)),
        "open_governance_tasks": len(open_tasks),
        "pending_overflow_count": state.get("pending_overflow_count", 0),
        "open_governance_items": [_governance_item(t) for t in open_tasks[:10]],
        "pending_proposals": [
            {**p, "evidence_task_titles": {tid: task_map[tid].title[:120]
                                           for tid in (p.get("evidence_tasks") or [])[:8] if tid in task_map}}
            for p in state["pending_proposals"]
        ],
        "max_open_governance_tasks": cfg["max_open_governance_tasks"],
        **{k: state[k] for k in ("card_health", "velocity", "kpis", "cursor_audit_seq", "coverage_gaps", "recent_runs",
                                 "card_drift", "roi_summary", "last_curate_task_id", "last_curate_at",
                                 "last_collect_at", "last_fast_run_at", "last_slow_run_at")},
    }


def _feed_order(item: dict) -> tuple:
    return (-(item.get("recorded_at") or 0), item["project_id"])


def _overview_runs(runs: list[dict], pid: str) -> list[dict]:
    fields = ("run_id", "recorded_at", "mode", "summary", "no_action_reason", "proposals_count",
              "suppressed_proposals_count", "suppressed_proposals",
              "retire_candidates_count", "open_governance_tasks", "max_open_governance_tasks",
              "governance_budget_remaining", "governance_budget_available", "dossier_sha256",
              "auto_created_task", "auto_governance_skipped_reason")
    result = []
    for run in runs:
        public = {k: run[k] for k in fields if k in run}
        for key, schema in (("retire_candidates", _RETIRE), ("merge_candidates", _MERGE), ("renew_candidates", _RENEW)):
            public[key] = [{k: c[k] for k in schema["properties"] if k in c} for c in run.get(key, [])]
        result.append({**public, "project_id": pid})
    return sorted(result, key=_feed_order)


def _overview_proposals(db: StateDB, project: dict) -> list[dict]:
    pid = project["project_id"]
    run_times = {r["run_id"]: r.get("recorded_at") for r in project["recent_runs"] if "run_id" in r}
    fields = (*_PROPOSAL["properties"], "evidence_task_titles", "run_id", "governance_budget_available",
              "proposal_id", "status", "adopted_task_id", "dismissed_reason")
    proposals = []
    for proposal in project["pending_proposals"]:
        run_id = proposal.get("run_id")
        recorded_at = proposal.get("recorded_at")
        if recorded_at is None:
            # Legacy proposals can outlive their run in the bounded recent history.
            if run_id and run_id not in run_times:
                audit = db.list_audit(pid, entity_type="compound", entity_id=run_id, action="distill_recorded", limit=1)
                run_times[run_id] = audit[0]["created_at"] if audit else None
            recorded_at = run_times.get(run_id)
        public = {k: proposal[k] for k in fields if k in proposal}
        proposals.append({**public, "project_id": pid, "recorded_at": recorded_at})
    return sorted(proposals, key=_feed_order)


def build_compound_global_overview(
    db: StateDB, project_records: Sequence[Any], *, now: float | None = None,
) -> dict[str, Any]:
    """Project only the supplied registry records into the board and its bounded feeds."""
    ts = time.time() if now is None else now
    projects = []
    proposals = []
    runs = []
    cards = []
    due = []
    records = [(getattr(rec, "spec", rec), getattr(rec, "state", "active")) for rec in project_records]
    for spec, state in sorted(records, key=lambda pair: pair[0].project_id):
        pid = spec.project_id
        project = build_compound_status_view(db, spec, now=ts, include_cards=True)
        project["state"] = state
        project["recent_runs"] = _overview_runs(project["recent_runs"], pid)
        project["pending_proposals"] = _overview_proposals(db, project)
        proposals.extend(project["pending_proposals"])
        runs.extend(project["recent_runs"])
        cards.extend(project["cards"])
        triggers = project["triggers"]
        if project["enabled"] and triggers["due"]:
            due.append({"project_id": pid, "recommended_mode": triggers["recommended_mode"], "reasons": triggers["reasons"]})
        projects.append(project)

    summary = {
        "total_projects": len(projects), "enabled_projects": sum(p["enabled"] for p in projects),
        "total_active_cards": sum(c["status"] == "active" for c in cards),
        "total_expired_cards": sum(c["expired"] for c in cards),
        "total_invalid_cards": sum(len(p["invalid_cards"]) for p in projects), "total_cards": len(cards),
        "total_broken_anchors": sum(p["card_drift"].get("broken_anchor_count", 0) for p in projects),
        "roi_summary": _cohort_totals([p["roi_summary"] for p in projects]),
        "total_pending_proposals": sum(p["status"] == "pending" for p in proposals), "total_recent_runs": len(runs),
        "total_retire_candidates": sum(r.get("retire_candidates_count", len(r.get("retire_candidates", []))) for r in runs),
        "projects_due": due,
    }
    cards.sort(key=lambda c: (not c["expired"], c["status"] != "active", -_iso_timestamp(c["verified_at"]),
                              c["project_id"], c["card_id"]))
    proposals.sort(key=lambda p: (p["status"] != "pending", _feed_order(p)))
    return {"generated_at": ts, "summary": summary, "projects": projects, "global_cards": cards[:200],
            "global_proposals": proposals[:60], "global_runs": sorted(runs, key=_feed_order)[:40]}
