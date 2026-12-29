"""Render the project guide from the same policy and prefix resolvers used by the service."""
import json
import shlex

from ...harnesses import HarnessRegistry
from ...core.policy import delivery_mode_for
from ...core.projects import resolve_compound_summary_language, resolve_project_summary_language
from ...core.review_policy import public_review_settings
from ...core.tasks import resolve_prefix_for_labels
from ...core.tasks.dag_context import resolve_global_conventions
from ...core.tasks.path_guidance import agent_path_capabilities, path_instruction
from ...core.tasks.path_scope import resolve_path_scope_policy
from ...pipeline import resolve_goal_catalog_track_policy
from ...pipeline.github_policy import resolve_github_sync_policy
from ...pipeline.milestone_views import has_acceptance_rules, parse_acceptance_rules, parse_milestone_views
from ...plugins.protocol import resolve_review_mode
from ...pipeline.review_policy import has_review_routing_policy, ordered_exempt_labels, pre_land_config
from .compound import append_compound_guide_rule


def _category_labels(prefix_rules):
    category_labels: list[dict[str, str]] = []
    seen = set()
    for rule in prefix_rules:
        lbl = str(rule.get("label") or "").strip()
        pre = resolve_prefix_for_labels([lbl], [rule])
        if not pre or lbl.casefold() in seen:
            continue
        seen.add(lbl.casefold())
        entry: dict[str, str] = {"label": lbl, "prefix": pre}
        desc = str(rule.get("description") or "").strip()
        if desc:
            entry["description"] = desc
        category_labels.append(entry)
    return category_labels


def _path_scope_rule(config, caps):
    policy = resolve_path_scope_policy(config)
    rule = path_instruction(caps)
    if caps["mode"] == "read_only":
        return "This project is read-only. " + rule
    if caps["mode"] == "strict":
        return "Strict path policy. " + rule
    if caps["automatic_delivery"]:
        return ("Adaptive path coordination is active. The plan may be empty. " + rule +
                " Follow path_advisory and the current claim receipt. Use dcp res for shared runtime resources.")
    pending = rule + " "
    exceptions = []
    if policy.allow_new_sibling_splits:
        exceptions.append("a sibling of a concrete owned file or a module in its matching stem subpackage")
    if policy.allow_new_test_files and policy.new_test_prefixes:
        exceptions.append("a new test under " + ", ".join(policy.new_test_prefixes))
    if not exceptions:
        return pending + "The project allows no new-file exceptions outside the declared paths."
    return (pending + "Only files verified as newly added against the diff base can qualify outside the declared paths: "
            + " or ".join(exceptions) + ". Protected paths, another task's exclusive lease, and exact "
            "shared reservations are excluded.")


def _recovery_rule(commands):
    return (
        f"Check `{commands['status_operation']}` after a wait timeout or a path wait. Track the existing operation. "
        "To stop a queued or running operation explicitly, run `dcp operations cancel --operation <OP_ID>` "
        "(or replace an active delivery with `dcp land --supersede <OLD_OP_ID>`). "
        "When the base advances, let Core recheck and update the branch if required. "
        "For parallel merge conflicts or combined integration failures, read the attached intervening task contracts "
        "(`conflict_context` / `delivery_conflict`) and reconcile both sides' requirements in the original worktree "
        "before retesting and resubmitting; escalate genuine requirement contradictions. Reproduce review findings, "
        "repair the checklist and retest before submitting a new commit. For infrastructure failures, retry only "
        "after recovery and within budget. Stop identical retries without new evidence and record a resume point. "
        "Escalate only unresolved requirements, authorization or mandatory signoff. For rework_arbitration read the "
        "current decision_id. For an uncertain operation verify external side effects, then settle the observed "
        f"version with `{commands['resolve']}`."
    )


def _append_global_conventions(md_lines, conventions):
    if not conventions:
        return
    md_lines.extend(["", "## Global Conventions"])
    md_lines.extend(f"- {rule}" for rule in conventions)


def _summary_language_meta(config):
    proj_lang = resolve_project_summary_language(config)
    comp_lang = resolve_compound_summary_language(config)
    suffix = f" (compound override: `{comp_lang}`)" if comp_lang != proj_lang else ""
    return proj_lang, comp_lang, f"- **Summary Language**: `{proj_lang}`{suffix}"


def _build_guide_commands(
    pid: str,
    *,
    category: str,
    track_flag: str,
    gc_enabled: bool,
    has_catalog_path: bool,
    github_sync_enabled: bool,
    delivery_mode: str,
    omit_ordinary_paths: bool = False,
) -> dict[str, str]:
    paths_flag = "" if omit_ordinary_paths else " --paths <path>"
    commands: dict[str, str] = {
        "guide": f"dcp guide --project {pid}",
        "candidate_checks": f"dcp project explain --project {pid} --task <TASK_ID> --base <BASE_SHA> --commit HEAD",
        "init": f"dcp project init --project {pid}",
        "list": f"dcp task list --project {pid}",
        "next": f"dcp task next --project {pid} --limit 5",
        "add": (
            f'dcp task add --project {pid} --title "<title>"{category}{track_flag} '
            f'--priority 20{paths_flag} --ac "<criterion>"'
        ),
        **(
            {
                "add_gate": (
                    f'dcp task add --project {pid} --title "<title>"{category} --track gate '
                    f'--priority 10{paths_flag} --ac "<criterion>"'
                ),
            }
            if gc_enabled
            else {}
        ),
        "add_blocked": (
            f'dcp task add --project {pid} --title "<title>"{category}{track_flag} '
            f'--blocked-reason "<reason>" --block-kind external_wait --defer-hours 24'
        ),
        "add_sync_github": (
            f'dcp task add --project {pid} --title "<title>"{category}{track_flag} --sync-github'
        ),
        "update": (
            f'dcp task update --project {pid} --id <TASK_ID> --add-label <label>{paths_flag} --reason "<reason>"'
            if not gc_enabled
            else f'dcp task update --project {pid} --id <TASK_ID> --track <bug|roadmap|chore|post-gate|gate>{paths_flag} --reason "<reason>"'
        ),
        "claim": f"dcp task claim --project {pid} --id <TASK_ID> --harness <HARNESS> --author-model <model>",
        "claim_worktree": (
            f"dcp task claim --project {pid} --id <TASK_ID> --harness <HARNESS> --worktree --author-model <model>"
        ),
        "block": f'dcp task block --project {pid} --id <TASK_ID> --claim-token <TOKEN> --kind external_wait --reason "<reason>"',
        "unblock": f'dcp task unblock --project {pid} --id <TASK_ID> --note "<note>"',
        "escalate": (
            f'dcp task escalate --project {pid} --id <TASK_ID> --harness <HARNESS> --claim-token <TOKEN> --reason "<decision needed>" '
            f'--question "<question>" --option "Approve & unblock::approve_and_unblock::Proceed with authorized input"'
        ),
        "decision": (
            f"dcp task decision --project {pid} --id <TASK_ID> --decision-id <DECISION_ID> "
            """--answer '{"question_id":"<QUESTION_ID>","option_id":"<OPTION_ID>"}'"""
        ),
        "evidence_wait": (
            f'dcp task evidence-wait --project {pid} --id <TASK_ID> --reason "<waiting runtime evidence>" --commit <SHA>'
        ),
        "rebuttal": (
            f'dcp task rebuttal --project {pid} --id <TASK_ID> --finding-id <FID> --commit <SHA> --evidence "<proof>"'
        ),
        "context": f"dcp task context --project {pid} --id <TASK_ID>",
        "ack": f"dcp task ack --project {pid} --id <TASK_ID> --rev <REV> --claim-token <TOKEN>",
        "status_operation": f"dcp status --project {pid} --operation <OP_ID>",
        "resolve": (f"dcp recover resolve --project {pid} --operation <OP_ID> --version <VER> "
                    """--outcome <verified-outcome> --evidence '{"verified":"<evidence>"}'"""),
        "land": f"dcp land --wait --project {pid} --commit <SHA> --task <TASK_ID> --claim-token <TOKEN>",
        "catalog_governance": (
            f'dcp land --wait --project {pid} --commit <SHA> --catalog-governance-reason "<reason>"'
        ),
        "sync_github": f"dcp task sync-github --project {pid}",
    }
    if not has_catalog_path:
        del commands["catalog_governance"]
    if not github_sync_enabled:
        del commands["add_sync_github"], commands["sync_github"]
    if delivery_mode == "github_pr":
        for key in ("land", "catalog_governance"):
            if key in commands:
                commands[key] += " --pr <PR_NUMBER>"
    return commands


def build_guide(spec, prefix_rules, review_gate, *, compact=False):
    pid = spec.project_id
    cfg = spec.config if isinstance(spec.config, dict) else {}
    gh_policy = resolve_github_sync_policy(spec)
    task_authority = gh_policy["task_authority"]
    github_sync_enabled = gh_policy["enabled"]
    github_sync_auto_pull = gh_policy["auto_pull"]
    delivery_mode = delivery_mode_for(spec.provider, cfg)

    category_labels = _category_labels(prefix_rules)
    harness_options = HarnessRegistry(cfg).list_harnesses()
    category = " --label " + shlex.quote(category_labels[0]["label"]) if category_labels else ""
    goal_catalog_policy = resolve_goal_catalog_track_policy(cfg)
    gc_enabled = bool(goal_catalog_policy["enabled"])
    track_flag = " --track bug" if gc_enabled else ""
    has_catalog_path = bool(
        gc_enabled and isinstance(cfg.get("goal_catalog"), dict) and cfg["goal_catalog"].get("repo_relpath")
    )
    caps = agent_path_capabilities(cfg)
    omit_paths = bool(caps.get("mode") == "adaptive" and caps.get("automatic_delivery") is True and caps.get("parallel_paths") is True)
    commands = _build_guide_commands(
        pid, category=category, track_flag=track_flag, gc_enabled=gc_enabled,
        has_catalog_path=has_catalog_path, github_sync_enabled=github_sync_enabled,
        delivery_mode=delivery_mode, omit_ordinary_paths=omit_paths,
    )
    delivery_rule = ("Confirm the candidate commit is pushed to the authoritative repository/staging ref "
                     "(for remote canonical repos push first, e.g. `git push <remote> HEAD:refs/staging/<TASK_ID>`; "
                     "local `dcp init` checkouts stage `dcp-local` automatically). "
                     f"Run `{commands['land']}`. Without --wait, exit 0 for HTTP 202 only confirms enqueue. "
                     "Check operation.state and task_completion.state (done or awaiting_acceptance). "
                     "On timeout retain and run follow_up_command.")
    recovery_rule = _recovery_rule(commands)
    scope_rule = _path_scope_rule(cfg, caps)
    prefix_summary = (
        ", ".join(f"`{it['label']}`->`{it['prefix']}`" for it in category_labels)
        if category_labels
        else "(none configured; auto-assigned `T-<N>`)"
    )
    harnesses_str = ", ".join(f"`{h}`" for h in harness_options)
    gh_status = "enabled" if github_sync_enabled else "disabled"
    proj_lang, comp_lang, lang_line = _summary_language_meta(cfg)
    md_lines = [
        f"# DCP Collaboration Guide: `{pid}`", "",
        f"- **Repo**: `{spec.repository_slug}` | **Branch**: `{spec.default_branch}` | **Provider**: `{spec.provider}` | **Delivery**: `{delivery_mode}`",
        f"- **Task Authority**: `{task_authority}` | **GitHub Sync**: `{gh_status}`, auto_close_on_complete={gh_policy['auto_close_on_complete']} (default False)",
        f"- **Category Labels -> Prefix**: {prefix_summary}",
        f"- **Allowed Harnesses**: {harnesses_str}", lang_line,
        f"- Claim in an isolated worktree with `{commands['claim_worktree']}`, then `cd` into the returned `worktree_path` before reading context or editing code. Codex and Antigravity always use their session env var (do not pass a conflicting `--owner`); `claude-code` (`CLAUDE_CODE_SESSION_ID`), `generic` (`DCP_THREAD_ID`), and `human --worktree` auto-resolve when available (otherwise pass `--owner`; aliases such as `claude` and `human` are accepted).",
    ]
    if caps["mode"] == "read_only":
        read_commands = {k: commands[k] for k in ("guide", "next", "context", "status_operation")}
        read_lines = [*md_lines[:-1], scope_rule, "```bash", *read_commands.values(), "```"]
        if compact:
            return {"project_id": pid, "task_authority": task_authority, "category_labels": category_labels,
                    "path_capabilities": caps, "commands": read_commands, "markdown": "\n".join(read_lines)}
    if compact:
        subset = {
            k: commands[k]
            for k in ("next", "claim", "claim_worktree", "context", "ack", "decision", "land", "status_operation", "resolve")
        }
        compact_cmds = [
            commands[k]
            for k in ("next", "claim_worktree", "context", "ack", "decision", "land", "status_operation", "resolve")
        ]
        return {"project_id": pid, "task_authority": task_authority, "category_labels": category_labels,
                "path_capabilities": caps,
                "commands": subset, "markdown": "\n".join([*md_lines, scope_rule, delivery_rule, recovery_rule, "```bash",
                                                          *compact_cmds, "```"])}
    md_lines.append("## Rules")
    milestone_views = parse_milestone_views(cfg)
    milestone_views_dicts = [v.to_dict() for v in milestone_views]
    has_acc_rules = has_acceptance_rules(cfg)
    acc_rules_dict = parse_acceptance_rules(cfg).to_dict() if has_acc_rules else None

    rules = [
        ("Local-First DCP TaskBoard is the task authority." if task_authority == "dcp"
         else "GitHub Issues are the task authority; DCP mirrors them."),
        delivery_rule, recovery_rule,
        "**NEVER** bypass `task add` / `task update` by calling raw external Issue CLIs (e.g. `gh issue create`/`edit`).",
        f"Run `{commands['init']}` once at repo root to write `.dcp.toml`. Read tasks from tasks[] and the author packet from context. Use the worktree binding for the claim credential. Keep raw machine receipts out of logs. If context.spec_changed, read the revised contract before acknowledging it.",
        "On `task update`, `--add-label`/`--remove-label`/`--track` edit labels incrementally; `--label` replaces ALL existing labels (including category prefix labels).",
        "Pass `--author-model <model>` (or set `DCP_AUTHOR_MODEL`) on claim/land. "
        + (
            "Ordinary code paths need no `--paths` declaration (lean author context omits ordinary paths and lists "
            "only authorized protected/sensitive paths); "
            if caps.get("mode") == "adaptive" and caps.get("automatic_delivery") is True and caps.get("parallel_paths") is True
            else "`--paths` is an optional starting reference (not a file fence where adaptive rules apply); "
        )
        + "use `dcp task orchestrate` / `dcp task next` to identify independent top-level "
        "DAG tasks for parallel execution (gate/high-priority goal prerequisites automatically inherit priority). "
        + scope_rule +
        f" Inspect `global_conventions`, `upstream_dependencies`, and `downstream_dependents` in task context, trace "
        f"real callers/consumers end-to-end, and check candidate impact with `{commands['candidate_checks']}` before landing.",
        f"**Lifecycle FSM & Human Decisions**: When blocked by missing operator authorization, policy trade-off, or scope exception, **NEVER** bury it silently with `{commands['block']}`; call `task escalate` with structured options so it enters the human decision inbox immediately (automatically tagging the active session; pass `--harness` when multiple session env vars exist, or `--session`/`--session-label` if needed). Use `task block --kind external_wait` only for objective external waits (and `--kind parked` for long-term deferred items). Use `{commands['evidence_wait']}` after landing code that only awaits runtime evidence, and `{commands['rebuttal']}` to attach structured counter-evidence to an acceptance finding.",
        "**Hard vs Exploratory Criteria**: Use `--ac` for hard, blocking acceptance criteria that must be delivered and verified. Use optional `--exploratory-ac` for side-by-side discovery/observation items that require an evidence-backed conclusion (or a concrete negative/no-action/deferred rationale) without blocking the main task on honest negative findings.",
    ]
    pre_cfg = pre_land_config(spec)
    review_routing = {}
    if has_review_routing_policy(pre_cfg):
        review_routing = {
            "mode": pre_cfg.get("mode", "off"),
            "exempt_labels": ordered_exempt_labels(pre_cfg),
            **({"exempt_guidance": pre_cfg["exempt_guidance"]} if "exempt_guidance" in pre_cfg else {}),
            "custom_review_profiles": {
                name: {k: profile[k] for k in ("mode", "summary", "focus_checks", "explicitly_out_of_scope",
                                                "blocker_criteria", "allow_reject_on_major") if k in profile}
                for name, profile in pre_cfg.get("custom_review_profiles", {}).items()
            },
            "profile_routing_rules": pre_cfg.get("profile_routing_rules", []),
            "non_code_globs": pre_cfg.get("non_code_globs", []),
            "production_input_globs": pre_cfg.get("production_input_globs", []),
        }
        rules.append(
            "Before creating or updating a non-code task, check **Review Profiles & Exemption** "
            "for the appropriate exempt or scoped label, or an automatic path rule."
        )
    if gc_enabled:
        req_word = "**REQUIRED**" if goal_catalog_policy["require_track_label"] else "recommended"
        cat_note = (
            " A matching Category Label (`--label <category>`) is also **REQUIRED**."
            if goal_catalog_policy["require_category_label"] and category_labels
            else ""
        )
        rules.append("Before claiming a --track gate task, bind it to a goal_catalog node or add it to a bound task’s depends_on.")
        category_rule = "Separate **Category Label** (ID prefix) from " if category_labels else ""
        rules.append(
            f"This project uses a Goal Catalog. {category_rule}**Task Track** (`--track <bug|roadmap|chore|post-gate|gate>`, {req_word} on task creation).{cat_note}"
        )
    append_compound_guide_rule(rules, cfg, commands)
    md_lines.extend(f"{i}. {rule}" for i, rule in enumerate(rules, 1))

    if gc_enabled:
        md_lines.extend(
            [
                "",
                "## Task Tracks (Goal Catalog)",
                f"- **Enforcement**: `require_track_label={goal_catalog_policy['require_track_label']}`, "
                f"`require_category_label={goal_catalog_policy['require_category_label']}`",
            ]
        )
        for tspec in goal_catalog_policy["tracks"]:
            md_lines.append(
                f"- `--track {tspec['track']}` (label `{tspec['label']}`): {tspec['description']}"
            )
        if goal_catalog_policy["gate_scope_labels"]:
            extra_g = ", ".join(f"`{x}`" for x in goal_catalog_policy["gate_scope_labels"])
            md_lines.append(f"- Custom gate scope labels: {extra_g}")
        if goal_catalog_policy["non_gate_labels"]:
            extra_ng = ", ".join(f"`{x}`" for x in goal_catalog_policy["non_gate_labels"])
            md_lines.append(f"- Custom non-gate excluded labels: {extra_ng}")
    if milestone_views:
        md_lines.extend(
            [
                "",
                "## Milestone Views",
                "Milestone progress views are projected live from task `depends_on` DAGs and labels. "
                "Linking a task upstream of an anchor via `depends_on` automatically places it into the "
                "milestone closure without editing any secondary catalog file.",
            ]
        )
        for mv in milestone_views:
            tag = " (default)" if mv.default else ""
            parts: list[str] = []
            if mv.anchor_tasks:
                anchors = ", ".join(f"`{aid}`" for aid in mv.anchor_tasks)
                parts.append(f"anchors: {anchors}")
            if mv.include_labels:
                inc = ", ".join(f"`{lbl}`" for lbl in mv.include_labels)
                parts.append(f"include_labels: {inc}")
            if mv.exclude_labels:
                exc = ", ".join(f"`{lbl}`" for lbl in mv.exclude_labels)
                parts.append(f"exclude_labels (label-match only): {exc}")
            detail = "; ".join(parts) if parts else "no anchors or labels configured"
            desc_suffix = f" — {mv.description}" if mv.description else ""
            md_lines.append(f"- **{mv.name}** (`{mv.id}`){tag}: {detail}{desc_suffix}")
    if acc_rules_dict is not None:
        md_lines.extend(
            [
                "",
                "## Acceptance Rules (`review.signoff`)",
            ]
        )
        rule_parts: list[str] = [
            f"default_requires_acceptance=`{acc_rules_dict['default_requires_acceptance']}`"
        ]
        if acc_rules_dict["require_acceptance_max_priority"] is not None:
            rule_parts.append(
                f"priority <= `{acc_rules_dict['require_acceptance_max_priority']}` requires independent acceptance"
            )
        for key in ("require_acceptance_labels", "exempt_labels", "human_signoff_labels", "human_signoff_paths"):
            if acc_rules_dict[key]:
                values = ", ".join(f"`{value}`" for value in acc_rules_dict[key])
                rule_parts.append(f"{key}: {values}")
        if acc_rules_dict["human_signoff_anchors"]:
            rule_parts.append("human_signoff_anchors=`True` (milestone anchor tasks require human signoff)")
        if acc_rules_dict["auto_accept_when_goal_awarded"] is False:
            rule_parts.append("auto_accept_when_goal_awarded=`False` (awarding a goal does not auto-accept the task)")
        for rp in rule_parts:
            md_lines.append(f"- {rp}")

    if review_routing:
        md_lines.extend(["", "## Review Profiles & Exemption (`review.pre_land`)",
                         "Check task context for the expected profile. Exempt reviews always require safe non-code artifacts. "
                         "Scoped profiles allow code when their matching rule sets require_non_code=false. Code, an "
                         "executable or a protected input falls back to `code_strict` under non-code routing.", ""])
        if review_routing["profile_routing_rules"]:
            md_lines.append("The first matching rule wins. Path matchers must cover every delivered file.")
        for i, rule in enumerate(review_routing["profile_routing_rules"], 1):
            matchers = [f"{name}: " + ", ".join(f"`{v}`" for v in rule[key])
                        for name, key in (("labels", "match_labels"), ("globs", "match_globs"),
                                          ("prefixes", "match_path_prefixes")) if rule[key]]
            non_code = rule["profile"] != "code_strict" and (rule["profile"] == "exempt" or rule["require_non_code"])
            scope = " (non-code only)" if non_code else ""
            if rule["profile"] != "code_strict" and not non_code:
                scope = " (explicitly allows code)"
            guidance = f" — {rule['guidance']}" if "guidance" in rule else ""
            md_lines.append(f"{i}. `{rule['profile']}`{scope} — {'; '.join(matchers)}{guidance}")
        for name, profile in review_routing["custom_review_profiles"].items():
            severity = "blocker/major" if profile["allow_reject_on_major"] else "blocker only"
            md_lines.append(f"- `{name}` — {profile['summary']}. Focus: {'; '.join(profile['focus_checks'])}. "
                            f"Reject on: {severity}.")
        if review_routing["non_code_globs"] and "artifact_integrity" in pre_cfg.get("review_profiles", ["artifact_integrity"]):
            md_lines.append("- Automatic `artifact_integrity` globs: " +
                            ", ".join(f"`{g}`" for g in review_routing["non_code_globs"]))
        if review_routing["production_input_globs"]:
            md_lines.append("- Protected input globs: " + ", ".join(f"`{g}`" for g in review_routing["production_input_globs"]))
        if review_routing["exempt_labels"]:
            if "exempt_guidance" in review_routing:
                md_lines.extend(["", review_routing["exempt_guidance"]])
            md_lines.extend(["", "After a review rejection, adding an exempt label requires operator "
                             "(`projects:write`) authority.", "```bash"])
            exempt_paths = "" if omit_paths else '--paths "<path>" '
            for label in review_routing["exempt_labels"]:
                quoted = shlex.quote(label)
                md_lines.extend([f'dcp task add --project {pid} --title "<title>"{category}{track_flag} '
                                 f'{exempt_paths}--ac "<criterion>" --label {quoted}',
                                 f'dcp task update --project {pid} --id <TASK_ID> --add-label {quoted} --reason "<reason>"'])
            md_lines.append("```")
    md_lines.extend(
        [
            "",
            "## Standard Commands",
            "```bash",
            commands["add"],
            *([commands["add_gate"]] if "add_gate" in commands else []),
            commands["add_blocked"],
            *([commands["add_sync_github"]] if github_sync_enabled else []),
            commands["update"],
            commands["claim_worktree"],
            commands["escalate"],
            commands["land"],
            *([commands["catalog_governance"]] if "catalog_governance" in commands else []),
            "```",
        ]
    )
    conventions = list(resolve_global_conventions(cfg))
    _append_global_conventions(md_lines, conventions)
    public_review = public_review_settings(cfg)
    post_land = public_review["post_land"]
    public_rubrics = {key: post_land[key] for key in ("rubric_notes", "path_rubrics") if key in post_land}
    if public_rubrics:
        md_lines.extend(["", "## Acceptance Review Rubrics (`review.post_land`)", "```json",
                         json.dumps(public_rubrics, ensure_ascii=False, indent=2), "```"])
    md_lines.append(f"Author context: `GET /v1/projects/{pid}/tasks/<TASK_ID>/context?view=author&paths=lean` (use `task context --full` for diagnostics).")
    if caps["mode"] == "read_only":
        md_lines, commands = read_lines, read_commands
    markdown = "\n".join(md_lines)
    return {
        "project_id": spec.project_id,
        "repository_slug": spec.repository_slug,
        "default_branch": spec.default_branch,
        "provider": spec.provider,
        "task_authority": task_authority,
        "github_sync_enabled": github_sync_enabled,
        "github_sync_auto_pull": github_sync_auto_pull,
        "delivery_mode": delivery_mode, "summary_language": proj_lang, "compound_summary_language": comp_lang,
        "category_labels": category_labels,
        "harness_options": harness_options, "path_capabilities": caps,
        "goal_catalog_policy": goal_catalog_policy,
        "milestone_views": milestone_views_dicts,
        "global_conventions": conventions,
        "review": {**public_review, "mode": resolve_review_mode(spec, review_gate),
                   "pre_land": review_routing or {"mode": pre_cfg.get("mode", "off")}},
        "commands": commands,
        "markdown": markdown,
    }
