"""Typed goal-linked dependency semantics, deterministic predicates, and read-only graph diagnostics.

Preserves `depends_on` as the authoritative hard start prerequisite while adding validated
typed links (`acceptance`, `conditional`, `affiliation`, `optional`) and explicit standalone
task justification without requiring SQLite schema migrations.
"""

from __future__ import annotations

import re
from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from ..errors import ValidationError
from ..schema import canonical_text, check_exact_keys, check_text, loads_strict_json, require

TYPED_LINK_KINDS: tuple[str, ...] = ("acceptance", "conditional", "affiliation", "optional")
TYPED_LINK_KIND_SET: frozenset[str] = frozenset(TYPED_LINK_KINDS)
ALL_DEPENDENCY_KINDS: tuple[str, ...] = ("start", *TYPED_LINK_KINDS)
HARD_LINK_KINDS: frozenset[str] = frozenset({"start", "acceptance", "conditional"})
NON_GATING_LINK_KINDS: frozenset[str] = frozenset({"affiliation", "optional"})

CONDITIONAL_GATE_PHASES: tuple[str, ...] = ("start", "acceptance", "run")
CONDITIONAL_GATE_PHASE_SET: frozenset[str] = frozenset(CONDITIONAL_GATE_PHASES)

CONDITION_TYPES: tuple[str, ...] = (
    "task_state_in",
    "label_present",
    "label_absent",
    "context_equals",
    "context_in",
    "phase_in",
    "all",
    "any",
)
CONDITION_TYPE_SET: frozenset[str] = frozenset(CONDITION_TYPES)

_VALID_TASK_STATES: frozenset[str] = frozenset(
    {"pending", "ready", "claimed", "verifying", "awaiting_acceptance", "blocked", "escalated", "done", "cancelled"}
)
_TERMINAL_STATES: frozenset[str] = frozenset({"done", "cancelled"})
_NON_GOAL_TRACK_LABELS: frozenset[str] = frozenset({"bug", "chore", "roadmap", "post-gate", "maintenance"})

MAX_DEPENDENCY_LINKS = 64
MAX_LINK_REASON_CHARS = 240
MAX_STANDALONE_REASON_CHARS = 300
MAX_CONDITION_DEPTH = 2
MAX_CONDITION_CLAUSES = 6

_SAFE_COND_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}\Z")
_CHAINED_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])([A-Za-z][A-Za-z0-9]{0,11})-(\d+)((?:\s*[/,]\s*\d+)+)(?![A-Za-z0-9_-]|\.[A-Za-z0-9])"
)
_GH_SHORTHAND_RE = re.compile(r"(?<![A-Za-z0-9_.-])#(\d+)(?![A-Za-z0-9_-]|\.[A-Za-z0-9])")


def _task_field(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, Mapping):
        return item.get(key, default)
    return getattr(item, key, default)


def _task_context(item: Any) -> Mapping[str, Any]:
    ctx = _task_field(item, "context", None)
    return ctx if isinstance(ctx, Mapping) else {}


def _task_labels_cf(item: Any) -> set[str]:
    ctx = _task_context(item)
    out = {
        str(lbl).strip().casefold()
        for lbl in (ctx.get("labels") or ())
        if isinstance(lbl, str) and lbl.strip()
    }
    env_v = ctx.get("env_tag")
    if isinstance(env_v, str) and env_v.strip():
        out.add(f"env:{env_v.strip().casefold()}")
    return out


def _normalize_target_task_id(raw: Any, *, self_task_id: str | None = None, field_name: str = "task_id") -> str:
    require(isinstance(raw, str), f"{field_name} must be a string")
    dep_id = check_text(raw.strip(), field_name, allow_whitespace=False, max_len=128)
    if re.fullmatch(r"#[0-9]+", dep_id):
        dep_id = "gh-" + dep_id[1:]
    if self_task_id and dep_id == self_task_id:
        raise ValidationError(f"task '{self_task_id}' cannot link to itself")
    return dep_id


def _normalize_state_list(raw: Any, field_name: str) -> list[str]:
    require(isinstance(raw, (list, tuple)) and 1 <= len(raw) <= len(_VALID_TASK_STATES),
            f"{field_name} must be a non-empty list of task states")
    states: list[str] = []
    for item in raw:
        require(isinstance(item, str), f"each {field_name} item must be a string")
        clean = item.strip().lower()
        if clean not in _VALID_TASK_STATES:
            raise ValidationError(f"invalid state {item!r} in {field_name}")
        if clean not in states:
            states.append(clean)
    return sorted(states)


def _is_scalar(val: Any) -> bool:
    return val is None or isinstance(val, (str, int, float, bool))


def normalize_standalone_reason(raw: Any) -> str | None:
    """Validate optional explicit rationale justifying a standalone task outside goal anchors."""
    if raw is None:
        return None
    require(isinstance(raw, str), "standalone_reason must be a string or null")
    cleaned = raw.strip()
    if not cleaned:
        return None
    return check_text(cleaned, "standalone_reason", max_len=MAX_STANDALONE_REASON_CHARS)


def normalize_condition(raw: Any, *, depth: int = 0) -> dict[str, Any]:
    """Validate and canonicalize a deterministic, machine-evaluatable conditional predicate."""
    require(isinstance(raw, Mapping), "condition must be a JSON object")
    raw_type = raw.get("type")
    require(isinstance(raw_type, str) and raw_type.strip(), "condition.type must be a non-empty string")
    ctype = raw_type.strip().lower()
    if ctype not in CONDITION_TYPE_SET:
        raise ValidationError(f"invalid condition.type {raw_type!r}; choose one of: {', '.join(CONDITION_TYPES)}")

    out: dict[str, Any] = {"type": ctype}
    if ctype == "task_state_in":
        check_exact_keys(raw, {"type", "states"}, "condition")
        out["states"] = _normalize_state_list(raw["states"], "condition.states")
        return out

    if "require_target_states" in raw and raw["require_target_states"] is not None:
        out["require_target_states"] = _normalize_state_list(
            raw["require_target_states"], "condition.require_target_states"
        )

    if ctype in ("label_present", "label_absent"):
        check_exact_keys(raw, {"type", "label"}, "condition", optional={"require_target_states"})
        require(isinstance(raw["label"], str), "condition.label must be a string")
        out["label"] = check_text(raw["label"].strip(), "condition.label", max_len=64)
        return out

    if ctype == "context_equals":
        check_exact_keys(raw, {"type", "key", "value"}, "condition", optional={"require_target_states"})
        require(isinstance(raw["key"], str) and _SAFE_COND_KEY_RE.fullmatch(raw["key"].strip()),
                "condition.key must match [A-Za-z0-9_.-]{1,64}")
        require(_is_scalar(raw["value"]), "condition.value must be a scalar (string, number, boolean, or null)")
        out["key"] = raw["key"].strip()
        out["value"] = raw["value"]
        return out

    if ctype == "context_in":
        check_exact_keys(raw, {"type", "key", "values"}, "condition", optional={"require_target_states"})
        require(isinstance(raw["key"], str) and _SAFE_COND_KEY_RE.fullmatch(raw["key"].strip()),
                "condition.key must match [A-Za-z0-9_.-]{1,64}")
        vals = raw["values"]
        require(isinstance(vals, (list, tuple)) and 1 <= len(vals) <= 16,
                "condition.values must be a list of 1..16 scalars")
        norm_vals: list[Any] = []
        for item in vals:
            require(_is_scalar(item), "each condition.values item must be a scalar")
            if item not in norm_vals:
                norm_vals.append(item)
        out["key"] = raw["key"].strip()
        out["values"] = norm_vals
        return out

    if ctype == "phase_in":
        check_exact_keys(raw, {"type", "phases"}, "condition", optional={"require_target_states"})
        raw_phases = raw["phases"]
        require(isinstance(raw_phases, (list, tuple)) and 1 <= len(raw_phases) <= len(CONDITIONAL_GATE_PHASES),
                "condition.phases must be a non-empty list of phases")
        phases: list[str] = []
        for p in raw_phases:
            require(isinstance(p, str), "each condition.phases item must be a string")
            cp = p.strip().lower()
            if cp not in CONDITIONAL_GATE_PHASE_SET:
                raise ValidationError(f"invalid phase {p!r} in condition.phases")
            if cp not in phases:
                phases.append(cp)
        out["phases"] = sorted(phases)
        return out

    # Combinators: all / any
    check_exact_keys(raw, {"type", "clauses"}, "condition", optional={"require_target_states"})
    require(depth < MAX_CONDITION_DEPTH, f"condition nesting depth exceeds maximum {MAX_CONDITION_DEPTH}")
    clauses = raw["clauses"]
    require(isinstance(clauses, (list, tuple)) and 1 <= len(clauses) <= MAX_CONDITION_CLAUSES,
            f"condition.clauses must be a list of 1..{MAX_CONDITION_CLAUSES} predicates")
    out["clauses"] = [normalize_condition(c, depth=depth + 1) for c in clauses]
    return out


def normalize_dependency_links(
    raw_links: Any,
    *,
    self_task_id: str | None = None,
) -> tuple[dict[str, Any], ...]:
    """Validate and canonicalize typed non-start dependency/affiliation links."""
    if raw_links is None:
        return ()
    require(isinstance(raw_links, (list, tuple)), "dependency_links must be a list of link objects")
    require(len(raw_links) <= MAX_DEPENDENCY_LINKS, f"dependency_links exceeds maximum {MAX_DEPENDENCY_LINKS}")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw_links):
        require(isinstance(item, Mapping), f"dependency_links[{idx}] must be an object")
        check_exact_keys(
            item,
            {"task_id", "kind"},
            f"dependency_links[{idx}]",
            optional={"gate_phase", "condition", "reason"},
        )
        tid = _normalize_target_task_id(item["task_id"], self_task_id=self_task_id,
                                        field_name=f"dependency_links[{idx}].task_id")
        raw_kind = item["kind"]
        require(isinstance(raw_kind, str) and raw_kind.strip(), f"dependency_links[{idx}].kind must be a string")
        kind = raw_kind.strip().lower()
        if kind == "start":
            raise ValidationError("start prerequisites must be declared in depends_on")
        if kind not in TYPED_LINK_KIND_SET:
            raise ValidationError(
                f"invalid dependency_links[{idx}].kind {raw_kind!r}; choose one of: {', '.join(TYPED_LINK_KINDS)}"
            )

        raw_phase = item.get("gate_phase")
        raw_cond = item.get("condition")
        if kind == "conditional":
            if raw_phase is None:
                gate_phase = "acceptance"
            else:
                require(isinstance(raw_phase, str), f"dependency_links[{idx}].gate_phase must be a string")
                gate_phase = raw_phase.strip().lower()
                if gate_phase not in CONDITIONAL_GATE_PHASE_SET:
                    raise ValidationError(
                        f"invalid gate_phase {raw_phase!r}; choose one of: {', '.join(CONDITIONAL_GATE_PHASES)}"
                    )
            require(raw_cond is not None, f"dependency_links[{idx}].condition is required for kind='conditional'")
            condition = normalize_condition(raw_cond)
        elif kind == "acceptance":
            if raw_phase is not None:
                require(isinstance(raw_phase, str) and raw_phase.strip().lower() == "acceptance",
                        f"dependency_links[{idx}].gate_phase must be 'acceptance' for kind='acceptance'")
            require(raw_cond is None, f"dependency_links[{idx}].condition is only allowed for kind='conditional'")
            gate_phase = "acceptance"
            condition = None
        else:
            if raw_phase is not None:
                require(isinstance(raw_phase, str) and raw_phase.strip().lower() == "none",
                        f"dependency_links[{idx}].gate_phase must be 'none' for kind={kind!r}")
            require(raw_cond is None, f"dependency_links[{idx}].condition is only allowed for kind='conditional'")
            gate_phase = "none"
            condition = None

        norm: dict[str, Any] = {"task_id": tid, "kind": kind, "gate_phase": gate_phase}
        if condition is not None:
            norm["condition"] = condition
        raw_reason = item.get("reason")
        if raw_reason is not None:
            require(isinstance(raw_reason, str), f"dependency_links[{idx}].reason must be a string")
            clean_reason = raw_reason.strip()
            if clean_reason:
                norm["reason"] = check_text(clean_reason, f"dependency_links[{idx}].reason", max_len=MAX_LINK_REASON_CHARS)

        dedup_key = canonical_text({k: v for k, v in norm.items() if k != "reason"})
        if dedup_key not in seen:
            seen.add(dedup_key)
            out.append(norm)
    return tuple(out)


def get_dependency_links(ctx: Mapping[str, Any] | None) -> tuple[dict[str, Any], ...]:
    """Read normalized typed dependency links from a task context (safe for legacy rows)."""
    if not isinstance(ctx, Mapping):
        return ()
    raw = ctx.get("dependency_links")
    if not isinstance(raw, (list, tuple)) or not raw:
        return ()
    out: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, Mapping) and item.get("task_id") and item.get("kind") in TYPED_LINK_KIND_SET:
            out.append(dict(item))
    return tuple(out)


def get_standalone_reason(ctx: Mapping[str, Any] | None) -> str | None:
    """Read optional standalone justification from a task context."""
    if not isinstance(ctx, Mapping):
        return None
    raw = ctx.get("standalone_reason")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def effective_dependency_edges(task_or_dict: Any) -> list[dict[str, Any]]:
    """Return unified typed edges (`depends_on` as `start` + typed `dependency_links`)."""
    edges: list[dict[str, Any]] = []
    for dep in _task_field(task_or_dict, "depends_on", ()) or ():
        dep_id = str(dep or "").strip()
        if dep_id:
            edges.append({"task_id": dep_id, "kind": "start", "gate_phase": "start", "hard": True})
    links = _task_field(task_or_dict, "dependency_links", None)
    if links is None:
        links = get_dependency_links(_task_context(task_or_dict))
    for link in links or ():
        if not isinstance(link, Mapping):
            continue
        tid = str(link.get("task_id") or "").strip()
        kind = str(link.get("kind") or "").strip().lower()
        if not tid or kind not in TYPED_LINK_KIND_SET:
            continue
        gate_phase = str(link.get("gate_phase") or ("acceptance" if kind == "acceptance" else "none"))
        entry: dict[str, Any] = {
            "task_id": tid,
            "kind": kind,
            "gate_phase": gate_phase,
            "hard": kind in HARD_LINK_KINDS,
        }
        if "condition" in link and isinstance(link["condition"], Mapping):
            entry["condition"] = dict(link["condition"])
        if link.get("reason"):
            entry["reason"] = str(link["reason"])
        edges.append(entry)
    return edges


def evaluate_condition_predicate(
    condition: Mapping[str, Any],
    task_or_dict: Any,
    *,
    phase: str,
    eval_context: Mapping[str, Any] | None = None,
) -> tuple[bool, tuple[str, ...]]:
    """Deterministically evaluate `(is_active, required_target_states)` for a conditional predicate."""
    ctype = str(condition.get("type") or "").strip().lower()
    if ctype == "task_state_in":
        req_states = tuple(str(s) for s in (condition.get("states") or ("done",)))
        return True, req_states or ("done",)

    req_raw = condition.get("require_target_states")
    required_states = tuple(str(s) for s in req_raw) if isinstance(req_raw, (list, tuple)) and req_raw else ("done",)

    if ctype in ("label_present", "label_absent"):
        labels = _task_labels_cf(task_or_dict)
        if eval_context and isinstance(eval_context.get("labels"), (list, tuple, set, frozenset)):
            labels = labels | {str(x).strip().casefold() for x in eval_context["labels"] if str(x).strip()}
        target_lbl = str(condition.get("label") or "").strip().casefold()
        present = target_lbl in labels
        return (present if ctype == "label_present" else not present), required_states

    if ctype in ("context_equals", "context_in"):
        key = str(condition.get("key") or "").strip()
        task_ctx = _task_context(task_or_dict)
        if eval_context is not None and key in eval_context:
            actual = eval_context[key]
        else:
            actual = task_ctx.get(key)
        if ctype == "context_equals":
            return (actual == condition.get("value")), required_states
        values = condition.get("values") or ()
        return (actual in values), required_states

    if ctype == "phase_in":
        phases = {str(p).strip().lower() for p in (condition.get("phases") or ())}
        return (phase.strip().lower() in phases), required_states

    if ctype in ("all", "any"):
        clauses = condition.get("clauses") or ()
        results = [
            evaluate_condition_predicate(c, task_or_dict, phase=phase, eval_context=eval_context)
            for c in clauses
            if isinstance(c, Mapping)
        ]
        if not results:
            return False, required_states
        active = all(a for a, _ in results) if ctype == "all" else any(a for a, _ in results)
        return active, required_states

    return False, required_states


def evaluate_conditional_link(
    link: Mapping[str, Any],
    task_or_dict: Any,
    target_state: str | None,
    *,
    phase: str,
    eval_context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate one `conditional` link against the target task's live state and evaluation phase."""
    gate_phase = str(link.get("gate_phase") or "acceptance").strip().lower()
    target_id = str(link.get("task_id") or "").strip()
    condition = link.get("condition")
    base: dict[str, Any] = {
        "task_id": target_id,
        "gate_phase": gate_phase,
        "target_state": target_state or "missing",
        "condition": dict(condition) if isinstance(condition, Mapping) else None,
        **({"reason": str(link["reason"])} if link.get("reason") else {}),
    }
    if not isinstance(condition, Mapping):
        return {**base, "active": False, "satisfied": False, "blocking": False, "status": "malformed"}
    if phase != "any" and gate_phase != phase:
        return {**base, "active": False, "satisfied": True, "blocking": False, "status": "other_phase"}
    eff_phase = gate_phase if phase == "any" else phase
    active, req_states = evaluate_condition_predicate(
        condition, task_or_dict, phase=eff_phase, eval_context=eval_context
    )
    if not active:
        return {
            **base,
            "active": False,
            "satisfied": True,
            "blocking": False,
            "required_target_states": list(req_states),
            "status": "inactive",
        }
    satisfied = target_state in req_states
    return {
        **base,
        "active": True,
        "satisfied": satisfied,
        "blocking": not satisfied,
        "required_target_states": list(req_states),
        "status": "satisfied" if satisfied else "unsatisfied",
    }


def resolve_dependency_link_aliases(
    conn: Any,
    project_id: str,
    task_id: str,
    links: tuple[dict[str, Any], ...],
    resolve_ids: Callable[[Any, str, str, tuple[str, ...]], tuple[str, ...]],
) -> tuple[dict[str, Any], ...]:
    """Resolve legacy task ID aliases on typed `dependency_links` targets."""
    if not links:
        return ()
    raw_targets = tuple(dict.fromkeys(str(link["task_id"]) for link in links))
    resolved_targets = resolve_ids(conn, project_id, task_id, raw_targets)
    mapping = dict(zip(raw_targets, resolved_targets, strict=False))
    remapped = [{**link, "task_id": mapping.get(link["task_id"], link["task_id"])} for link in links]
    return normalize_dependency_links(remapped, self_task_id=task_id)


def _hard_targets_from_row(depends_on_json: str, context_json: str) -> tuple[str, ...]:
    deps = list(loads_strict_json(depends_on_json))
    ctx = loads_strict_json(context_json) if context_json else {}
    for link in get_dependency_links(ctx):
        if link["kind"] in HARD_LINK_KINDS:
            deps.append(link["task_id"])
    return tuple(dict.fromkeys(deps))


def has_hard_dependency_cycle(
    conn: Any,
    project_id: str,
    task_id: str,
    start_deps: tuple[str, ...],
    typed_links: tuple[dict[str, Any], ...] = (),
) -> bool:
    """Return True if hard edges (`start`, `acceptance`, `conditional`) form a cycle through `task_id`."""
    hard_targets = tuple(dict.fromkeys([
        *start_deps,
        *(link["task_id"] for link in typed_links if link.get("kind") in HARD_LINK_KINDS),
    ]))
    if not hard_targets:
        return False
    if task_id in hard_targets:
        return True
    dep_map: dict[str, tuple[str, ...]] = {}
    for row in conn.execute(
        "SELECT task_id, depends_on_json, context_json FROM tasks WHERE project_id = ?",
        (project_id,),
    ).fetchall():
        dep_map[str(row["task_id"])] = _hard_targets_from_row(row["depends_on_json"], row["context_json"])
    dep_map[task_id] = hard_targets
    stack = list(hard_targets)
    visited: set[str] = set()
    while stack:
        cur_id = stack.pop()
        if cur_id == task_id:
            return True
        if cur_id in visited:
            continue
        visited.add(cur_id)
        for nxt in dep_map.get(cur_id, ()):
            if nxt == task_id:
                return True
            if nxt not in visited:
                stack.append(nxt)
    return False


def start_dependencies_satisfied(
    conn: Any,
    project_id: str,
    deps: tuple[str, ...],
    ctx: Mapping[str, Any] | None = None,
) -> bool:
    """Check whether all `start` (`depends_on`) and active `start`-phase `conditional` links are satisfied."""
    links = get_dependency_links(ctx)
    start_conds = [lnk for lnk in links if lnk["kind"] == "conditional" and lnk.get("gate_phase") == "start"]
    if not deps and not start_conds:
        return True
    needed = sorted({*deps, *(lnk["task_id"] for lnk in start_conds)})
    placeholders = ",".join("?" for _ in needed)
    states = {
        str(row["task_id"]): str(row["state"])
        for row in conn.execute(
            f"SELECT task_id, state FROM tasks WHERE project_id = ? AND task_id IN ({placeholders})",
            [project_id, *needed],
        ).fetchall()
    }
    if any(states.get(dep) != "done" for dep in deps):
        return False
    if not start_conds:
        return True
    pseudo_task = {"context": ctx or {}}
    for lnk in start_conds:
        ev = evaluate_conditional_link(lnk, pseudo_task, states.get(lnk["task_id"]), phase="start")
        if ev["blocking"]:
            return False
    return True


def evaluate_completion_dependencies(
    conn: Any,
    project_id: str,
    task: Any,
) -> dict[str, list[dict[str, Any]]]:
    """Evaluate `acceptance` and `acceptance`-phase `conditional` completion gates for `task`."""
    links = get_dependency_links(_task_context(task))
    relevant = [
        lnk for lnk in links
        if lnk["kind"] == "acceptance" or (lnk["kind"] == "conditional" and lnk.get("gate_phase") == "acceptance")
    ]
    if not relevant:
        return {"unsatisfied_acceptance": [], "unsatisfied_conditional": []}
    targets = sorted({lnk["task_id"] for lnk in relevant})
    placeholders = ",".join("?" for _ in targets)
    states = {
        str(row["task_id"]): str(row["state"])
        for row in conn.execute(
            f"SELECT task_id, state FROM tasks WHERE project_id = ? AND task_id IN ({placeholders})",
            [project_id, *targets],
        ).fetchall()
    }
    unsat_acc: list[dict[str, Any]] = []
    unsat_cond: list[dict[str, Any]] = []
    for lnk in relevant:
        t_state = states.get(lnk["task_id"])
        if lnk["kind"] == "acceptance":
            if t_state != "done":
                unsat_acc.append({
                    "task_id": lnk["task_id"],
                    "state": t_state or "missing",
                    **({"reason": lnk["reason"]} if lnk.get("reason") else {}),
                })
        else:
            ev = evaluate_conditional_link(lnk, task, t_state, phase="acceptance")
            if ev["blocking"]:
                unsat_cond.append(ev)
    return {"unsatisfied_acceptance": unsat_acc, "unsatisfied_conditional": unsat_cond}


def extract_task_references(
    task_or_dict: Any,
    known_task_ids: set[str],
    *,
    full_text_by_task: Mapping[str, str] | None = None,
) -> list[dict[str, str]]:
    """Extract existing project task IDs referenced in a task's acceptance criteria or description."""
    self_id = str(_task_field(task_or_dict, "task_id", "") or "").strip()
    if not known_task_ids:
        return []
    ctx = _task_context(task_or_dict)
    sources: list[tuple[str, str]] = []
    for idx, item in enumerate(_task_field(task_or_dict, "acceptance", ()) or ()):
        if isinstance(item, str) and item.strip():
            sources.append((f"acceptance[{idx}]", item))
    for idx, item in enumerate(ctx.get("exploratory_acceptance") or ()):
        if isinstance(item, str) and item.strip():
            sources.append((f"exploratory_acceptance[{idx}]", item))
    full_desc = (full_text_by_task or {}).get(self_id)
    if isinstance(full_desc, str) and full_desc.strip():
        sources.append(("description", full_desc))
    else:
        raw_desc = _task_field(task_or_dict, "description", None) or ctx.get("description")
        if isinstance(raw_desc, str) and raw_desc.strip():
            sources.append(("description", raw_desc))
        else:
            excerpt = ctx.get("description_excerpt")
            if isinstance(excerpt, str) and excerpt.strip():
                sources.append(("description_excerpt", excerpt))

    candidates = [tid for tid in known_task_ids if tid != self_id]
    if not candidates or not sources:
        return []
    # Match longest IDs first with strict non-identifier boundaries (allowing sentence punctuation).
    exact_re = re.compile(
        r"(?<![A-Za-z0-9_.-])("
        + "|".join(re.escape(tid) for tid in sorted(candidates, key=len, reverse=True))
        + r")(?![A-Za-z0-9_-]|\.[A-Za-z0-9])"
    )
    refs: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(ref_id: str, field_name: str) -> None:
        if ref_id == self_id or ref_id not in known_task_ids:
            return
        key = (ref_id, field_name)
        if key not in seen:
            seen.add(key)
            refs.append({"referenced_task_id": ref_id, "source_field": field_name})

    for field_name, text in sources:
        for match in exact_re.finditer(text):
            _add(match.group(1), field_name)
        for match in _CHAINED_REF_RE.finditer(text):
            prefix, first_num, tail = match.group(1), match.group(2), match.group(3)
            _add(f"{prefix}-{first_num}", field_name)
            for num in re.findall(r"\d+", tail):
                _add(f"{prefix}-{num}", field_name)
        for match in _GH_SHORTHAND_RE.finditer(text):
            _add(f"gh-{match.group(1)}", field_name)
    return refs


def _find_cycles_in_adj(nodes: Iterable[str], adj: Mapping[str, Sequence[str]]) -> list[list[str]]:
    """Iterative Tarjan/Kosaraju SCC cycle finder returning sorted cycles and self-loops."""
    node_set = set(nodes)
    visited: set[str] = set()
    order: list[str] = []
    reverse_adj: dict[str, list[str]] = defaultdict(list)
    for src in node_set:
        for dst in adj.get(src, ()):
            if dst in node_set:
                reverse_adj[dst].append(src)

    for root in sorted(node_set):
        if root in visited:
            continue
        stack: list[tuple[str, bool]] = [(root, False)]
        while stack:
            cur, exiting = stack.pop()
            if exiting:
                order.append(cur)
            elif cur not in visited:
                visited.add(cur)
                stack.append((cur, True))
                for nxt in adj.get(cur, ()):
                    if nxt in node_set and nxt not in visited:
                        stack.append((nxt, False))

    cycles: list[list[str]] = []
    remaining = set(visited)
    for root in reversed(order):
        if root not in remaining:
            continue
        group: list[str] = []
        todo = [root]
        remaining.remove(root)
        while todo:
            cur = todo.pop()
            group.append(cur)
            for prev in reverse_adj.get(cur, ()):
                if prev in remaining:
                    remaining.remove(prev)
                    todo.append(prev)
        if len(group) > 1 or root in adj.get(root, ()):
            cycles.append(sorted(group))
    cycles.sort()
    return cycles


def compute_typed_closure(
    tasks_by_id: Mapping[str, Any],
    anchor_ids: Sequence[str],
    *,
    include_labels: Sequence[str] = (),
    exclude_labels: Sequence[str] = (),
) -> dict[str, Any]:
    """Compute legacy `depends_on`, hard typed, and tracked (including affiliation/optional) closures."""
    present_anchors = [aid for aid in anchor_ids if aid in tasks_by_id]
    missing_anchors = [aid for aid in anchor_ids if aid not in tasks_by_id]

    def _bfs(edge_filter: Callable[[dict[str, Any]], bool]) -> dict[str, int]:
        depths: dict[str, int] = {}
        q: deque[tuple[str, int]] = deque()
        for aid in present_anchors:
            if aid not in depths:
                depths[aid] = 0
                q.append((aid, 0))
        while q:
            cur, d = q.popleft()
            for edge in effective_dependency_edges(tasks_by_id[cur]):
                if not edge_filter(edge):
                    continue
                target = edge["task_id"]
                if target in tasks_by_id and target not in depths:
                    depths[target] = d + 1
                    q.append((target, d + 1))
        return depths

    legacy_depths = _bfs(lambda e: e["kind"] == "start")
    hard_depths = _bfs(lambda e: e["kind"] in HARD_LINK_KINDS)
    tracked_depths = _bfs(lambda _e: True)

    # Reverse affiliation: tasks explicitly declaring `affiliation` to any task in tracked closure
    # (and their upstream edges) are visible under the goal without becoming hard gates.
    reverse_aff: dict[str, list[str]] = defaultdict(list)
    for tid, task in tasks_by_id.items():
        for edge in effective_dependency_edges(task):
            if edge["kind"] == "affiliation" and edge["task_id"] in tasks_by_id:
                reverse_aff[edge["task_id"]].append(tid)

    q_rev: deque[tuple[str, int]] = deque((tid, depth) for tid, depth in tracked_depths.items())
    while q_rev:
        cur, d = q_rev.popleft()
        for child in reverse_aff.get(cur, ()):
            if child not in tracked_depths:
                tracked_depths[child] = d + 1
                q_rev.append((child, d + 1))
        for edge in effective_dependency_edges(tasks_by_id[cur]):
            target = edge["task_id"]
            if target in tasks_by_id and target not in tracked_depths:
                tracked_depths[target] = d + 1
                q_rev.append((target, d + 1))

    inc_cf = {lbl.strip().casefold() for lbl in include_labels if isinstance(lbl, str) and lbl.strip()}
    exc_cf = {lbl.strip().casefold() for lbl in exclude_labels if isinstance(lbl, str) and lbl.strip()}
    label_only_ids: list[str] = []
    if inc_cf:
        for tid, task in tasks_by_id.items():
            if tid in tracked_depths:
                continue
            tlbls = _task_labels_cf(task)
            if (tlbls & inc_cf) and not (tlbls & exc_cf):
                label_only_ids.append(tid)
    label_only_ids.sort()

    optional_ids = sorted(tid for tid in tracked_depths if tid not in hard_depths)
    all_tracked = sorted(set(tracked_depths) | set(label_only_ids))
    return {
        "present_anchor_ids": present_anchors,
        "missing_anchor_ids": missing_anchors,
        "legacy_depends_on_ids": sorted(legacy_depths),
        "legacy_depth_by_task_id": legacy_depths,
        "hard_task_ids": sorted(hard_depths),
        "hard_depth_by_task_id": hard_depths,
        "tracked_dag_ids": sorted(tracked_depths),
        "tracked_depth_by_task_id": tracked_depths,
        "optional_task_ids": optional_ids,
        "label_only_task_ids": label_only_ids,
        "all_tracked_ids": all_tracked,
    }


def diagnose_goal_graph(
    tasks: Iterable[Any],
    *,
    anchor_ids: Sequence[str] = (),
    include_labels: Sequence[str] = (),
    exclude_labels: Sequence[str] = (),
    full_text_by_task: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run strictly read-only reachability, missing-link, cycle, and broken-dependency diagnostics."""
    tasks_by_id: dict[str, Any] = {}
    for task in tasks:
        tid = str(_task_field(task, "task_id", "") or "").strip()
        if tid:
            tasks_by_id[tid] = task
    known_ids = set(tasks_by_id)

    closure = compute_typed_closure(
        tasks_by_id,
        anchor_ids,
        include_labels=include_labels,
        exclude_labels=exclude_labels,
    )
    tracked_set = set(closure["all_tracked_ids"])

    # 1. Missing links from contract/description text references inside goal closure (or all tasks if no anchors)
    scan_ids = closure["all_tracked_ids"] if anchor_ids else sorted(known_ids)
    missing_links: list[dict[str, Any]] = []
    seen_missing: set[tuple[str, str]] = set()
    for src_id in scan_ids:
        src_task = tasks_by_id[src_id]
        src_edges = {e["task_id"] for e in effective_dependency_edges(src_task)}
        for ref in extract_task_references(src_task, known_ids, full_text_by_task=full_text_by_task):
            ref_id = ref["referenced_task_id"]
            if anchor_ids:
                unreachable = ref_id not in tracked_set
            else:
                unreachable = ref_id not in src_edges
            if unreachable and (src_id, ref_id) not in seen_missing:
                seen_missing.add((src_id, ref_id))
                ref_task = tasks_by_id[ref_id]
                missing_links.append({
                    "kind": "unreachable_contract_reference",
                    "source_task_id": src_id,
                    "referenced_task_id": ref_id,
                    "source_field": ref["source_field"],
                    "referenced_state": str(_task_field(ref_task, "state", "")),
                    "severity": "high",
                })

    # 2. Omitted open goal tasks vs justified standalone tasks
    omitted_tasks: list[dict[str, Any]] = []
    justified_standalone: list[dict[str, Any]] = []
    exc_cf = {lbl.strip().casefold() for lbl in exclude_labels if isinstance(lbl, str) and lbl.strip()}
    for tid in sorted(known_ids):
        task = tasks_by_id[tid]
        state = str(_task_field(task, "state", ""))
        ctx = _task_context(task)
        standalone_reason = get_standalone_reason(ctx)
        if standalone_reason:
            justified_standalone.append({
                "task_id": tid,
                "state": state,
                "standalone_reason": standalone_reason,
            })
        if not anchor_ids or tid in tracked_set or state in _TERMINAL_STATES:
            continue
        if standalone_reason:
            continue
        tlbls = _task_labels_cf(task)
        if tlbls & exc_cf:
            continue
        if tlbls & _NON_GOAL_TRACK_LABELS:
            continue
        alignment = ctx.get("goal_alignment")
        is_goal_track = isinstance(alignment, Mapping) and str(alignment.get("track") or "").lower() == "goal"
        has_gate_lbl = any(lbl.startswith("scope:gate") or lbl == "gate" for lbl in tlbls)
        omitted_tasks.append({
            "kind": "omitted_from_anchor_closure",
            "task_id": tid,
            "state": state,
            "title": str(_task_field(task, "title", "")),
            "goal_scoped": bool(is_goal_track or has_gate_lbl),
            "severity": "high" if (is_goal_track or has_gate_lbl) else "medium",
        })

    # 3. Cycles & broken/cancelled/conditional edge checks
    hard_adj: dict[str, list[str]] = defaultdict(list)
    all_adj: dict[str, list[str]] = defaultdict(list)
    broken_deps: list[dict[str, Any]] = []
    cond_evals: list[dict[str, Any]] = []

    for tid in sorted(known_ids):
        task = tasks_by_id[tid]
        task_state = str(_task_field(task, "state", ""))
        for edge in effective_dependency_edges(task):
            target = edge["task_id"]
            kind = edge["kind"]
            gate_phase = edge["gate_phase"]
            if target in tasks_by_id:
                all_adj[tid].append(target)
                if kind in HARD_LINK_KINDS:
                    hard_adj[tid].append(target)
            target_task = tasks_by_id.get(target)
            target_state = str(_task_field(target_task, "state", "")) if target_task is not None else None
            if kind == "conditional":
                ev = evaluate_conditional_link(edge, task, target_state, phase="any")
                cond_evals.append({"source_task_id": tid, "source_state": task_state, **ev})
            if task_state in _TERMINAL_STATES:
                continue
            if target_task is None:
                broken_deps.append({
                    "task_id": tid,
                    "target_task_id": target,
                    "kind": kind,
                    "gate_phase": gate_phase,
                    "issue": "missing_target",
                    "severity": "high" if kind in HARD_LINK_KINDS else "low",
                })
            elif target_state == "cancelled":
                is_hard_active = kind in ("start", "acceptance")
                if kind == "conditional":
                    ev = evaluate_conditional_link(edge, task, target_state, phase="any")
                    is_hard_active = bool(ev["blocking"])
                broken_deps.append({
                    "task_id": tid,
                    "target_task_id": target,
                    "kind": kind,
                    "gate_phase": gate_phase,
                    "issue": "cancelled_target",
                    "severity": "high" if is_hard_active else "low",
                })

    hard_cycles = _find_cycles_in_adj(known_ids, hard_adj)
    all_cycles = _find_cycles_in_adj(known_ids, all_adj)
    broken_hard = sum(1 for item in broken_deps if item["severity"] == "high")
    broken_opt = sum(1 for item in broken_deps if item["severity"] != "high")
    cond_blocking = sum(1 for item in cond_evals if item.get("blocking") and item.get("source_state") not in _TERMINAL_STATES)

    return {
        "closure": closure,
        "missing_links": missing_links,
        "omitted_tasks": omitted_tasks,
        "justified_standalone_tasks": justified_standalone,
        "cycles": {
            "hard_cycles": hard_cycles,
            "all_edge_cycles": all_cycles,
        },
        "broken_dependencies": broken_deps,
        "conditional_evaluations": cond_evals,
        "summary": {
            "missing_anchor_count": len(closure["missing_anchor_ids"]),
            "missing_link_count": len(missing_links),
            "omitted_task_count": len(omitted_tasks),
            "justified_standalone_count": len(justified_standalone),
            "hard_cycle_count": len(hard_cycles),
            "broken_hard_count": broken_hard,
            "broken_optional_count": broken_opt,
            "conditional_blocking_count": cond_blocking,
            "healthy": (
                not closure["missing_anchor_ids"]
                and not missing_links
                and not hard_cycles
                and broken_hard == 0
            ),
        },
    }
