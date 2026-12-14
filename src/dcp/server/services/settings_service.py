"""Public projections of project policy, and the narrow settings draft contract."""
from __future__ import annotations

import difflib
import json
import os
import re
import subprocess
import time
from dataclasses import asdict
from urllib.parse import urlsplit, urlunsplit

from ...core.policy import effective_config
from ...core.projects import (
    COMPOUND_SUBFEATURES, ProjectSpec, project_repo_targets, resolve_compound_config,
    resolve_compound_summary_language, resolve_git_backup_config, resolve_operator_notify_config,
    resolve_project_summary_language, validate_language_tag,
)
from ...core.schema import require
from ...core.review_policy import candidate_reviewer_config
from ...executors import acceptance_batch_policy
from ...core.service_presence import has_standalone_worker
from ...core.tasks.path_scope import resolve_path_scope_policy
from ...core.verify_policy import parse_commands
from ...pipeline.git_backup import load_git_backup_status
from ...pipeline.github_policy import resolve_github_sync_policy
from ...pipeline.goal_catalog import resolve_goal_catalog_track_policy
from ...pipeline.milestone_views import build_dependency_graph, parse_milestone_views, validate_milestone_views_config

TOGGLES = {"patrol.enabled", "operator_notify.enabled", "compound.enabled",
           *("compound." + feature for feature in COMPOUND_SUBFEATURES)}


def pick(mapping, keys):
    # Project config can predate schema validation. Nested objects need their own projection.
    if not isinstance(mapping, dict):
        return {}
    result = {}
    for key in keys.split():
        if key not in mapping:
            continue
        value = mapping[key]
        if value is None or type(value) in (str, bool, float, int):
            result[key] = value
        elif isinstance(value, (list, tuple)):
            result[key] = [v for v in value if type(v) in (str, bool, float, int)]
    return result


def manifest_linked(spec):
    """Inspect the registered Git target, including bare repositories. None means unreadable."""
    unknown = False
    targets = dict.fromkeys(project_repo_targets(spec))
    for repo, branch in targets:
        try:
            result = subprocess.run(["git", "-C", str(repo), "ls-tree", "--name-only", f"refs/heads/{branch}",
                                     "--", "project.toml"], capture_output=True, timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            unknown = True
            continue
        if result.returncode:
            unknown = True
        elif result.stdout.strip() == b"project.toml":
            return True
    return None if unknown or (spec.provider != "local" and not targets) else False


def prefix_rows(rows):
    require(isinstance(rows, list), "task_display_prefixes must be a list")
    labels = set()
    for row in rows:
        require(isinstance(row, dict) and set(row) == {"label", "prefix"}, "each prefix needs a label and prefix")
        label, prefix = row["label"], row["prefix"]
        require(isinstance(label, str) and label.strip() == label and label and label.isprintable(), "invalid label")
        require(isinstance(prefix, str) and re.fullmatch(r"[A-Z][A-Z0-9]{1,11}", prefix) and prefix != "GH",
                "invalid or reserved display prefix")
        require(label.casefold() not in labels, "duplicate category label")
        labels.add(label.casefold())
    return rows


def _toml_inline_table(row):
    parts = []
    for k, v in row.items():
        if v in (None, "", []):
            continue
        if isinstance(v, bool):
            if v:
                parts.append(f"{k} = true")
        elif isinstance(v, list):
            parts.append(f"{k} = [{', '.join(json.dumps(x, ensure_ascii=False) for x in v)}]")
        else:
            parts.append(f"{k} = {json.dumps(v, ensure_ascii=False)}")
    return "{ " + ", ".join(parts) + " }"


def _toml_fields(values):
    # Dotted keys belong before the first table header in a project manifest.
    lines = []
    for key, val in sorted(values.items()):
        if key == "task_display_prefixes":
            items = ["{ label = " + json.dumps(r["label"], ensure_ascii=False) +
                     ", prefix = " + json.dumps(r["prefix"]) + " }" for r in val]
            encoded = "[" + ", ".join(items) + "]"
        elif key == "milestone_views":
            encoded = "[" + ", ".join(_toml_inline_table(r) for r in val) + "]"
        else:
            encoded = json.dumps(val)
        lines.append(f"{key} = {encoded}\n")
    return lines


def prepare_draft(project, changes):
    require(isinstance(changes, dict) and changes, "changes must be a non-empty object")
    config = dict(project.spec.config)
    old = {}
    rendered_changes = {}
    removed_keys = []
    for key, value in changes.items():
        if key == "task_display_prefixes":
            if key in config:
                old[key] = [pick(row, "label prefix") for row in config[key]]
            rows = prefix_rows(value)
            config[key] = rows
            rendered_changes[key] = rows
            continue
        if key == "milestone_views":
            if key in config:
                old[key] = [v.to_dict() for v in parse_milestone_views(config)]
            normalized = validate_milestone_views_config(value)
            if normalized:
                config[key] = normalized
            else:
                config.pop(key, None)
            rendered_changes[key] = normalized
            continue
        if key == "summary_language":
            if "summary_language" in config:
                old[key] = config["summary_language"]
            elif "language" in config:
                old[key] = config["language"]
            if value is None or (isinstance(value, str) and not value.strip()):
                if "summary_language" in config:
                    removed_keys.append("summary_language")
                if "language" in config:
                    removed_keys.append("language")
                config.pop("summary_language", None)
                config.pop("language", None)
            else:
                tag = validate_language_tag(value, "config.summary_language")
                config["summary_language"] = tag
                rendered_changes[key] = tag
            continue
        if key == "compound.summary_language":
            base = dict(config.get("compound") or {})
            if base.get("summary_language"):
                old[key] = base["summary_language"]
            if value is None or (isinstance(value, str) and not value.strip()):
                if base.get("summary_language"):
                    removed_keys.append("compound.summary_language")
                base.pop("summary_language", None)
                if base:
                    config["compound"] = base
                else:
                    config.pop("compound", None)
            else:
                tag = validate_language_tag(value, "config.compound.summary_language")
                config["compound"] = {**base, "summary_language": tag}
                rendered_changes[key] = tag
            continue
        require(key in TOGGLES and type(value) is bool, "only supported settings toggles may be changed")
        section, field = key.split(".")
        base = config.get(section, {})
        if field in base:
            old[key] = base[field]
        config[section] = {**base, field: value}
        rendered_changes[key] = value
    spec = ProjectSpec.from_dict({**project.spec.to_dict(), "config": config})
    before, after = _toml_fields(old), _toml_fields(rendered_changes)
    return spec, {
        "toml": "".join(after),
        "diff": "".join(difflib.unified_diff(
            before, after, fromfile="a/project.toml", tofile="b/project.toml")),
        "removed_keys": removed_keys,
        "expected_updated_at": project.updated_at,
    }


def _milestone_anchor_candidates(tasks):
    non_cancelled = [t for t in tasks if str(t.get("state") or "") != "cancelled"]
    valid_ids = {str(t.get("task_id") or "").strip() for t in non_cancelled if str(t.get("task_id") or "").strip()}
    graph = build_dependency_graph(non_cancelled)
    deps_map, blocks_map = graph.get("depends_on") or {}, graph.get("blocks") or {}
    items = []
    for t in non_cancelled:
        tid = str(t.get("task_id") or "").strip()
        if not tid:
            continue
        ctx = t.get("context") if isinstance(t.get("context"), dict) else {}
        title = str(t.get("title") or tid).strip()
        if len(title) > 84:
            title = title[:83].rstrip() + "…"
        hl = ""
        for raw_lbl in list(t.get("labels") or ()) + list(ctx.get("labels") or ()):
            if not isinstance(raw_lbl, str):
                continue
            s = raw_lbl.strip()
            if s.casefold() == "dag:highlight":
                hl = "关键节点"
                break
            if s.casefold().startswith("dag:highlight:"):
                hl = s[len("dag:highlight:"):].strip() or "关键节点"
                break
        deps = [d for d in (deps_map.get(tid) or ()) if d in valid_ids]
        blocks = [b for b in (blocks_map.get(tid) or ()) if b in valid_ids]
        items.append({
            "id": tid, "disp": tid, "title": title, "state": str(t.get("state") or ""),
            "deps": deps, "hl": hl, "sink": bool(deps) and not blocks,
        })
    items.sort(key=lambda x: (
        0 if x["hl"] else 1,
        0 if (x["sink"] and x["state"] != "done") else (1 if x["state"] != "done" else (2 if x["sink"] else 3)),
        x["id"],
    ))
    return items


def backup_summary(db, spec):
    cfg = resolve_git_backup_config(spec)
    saved = load_git_backup_status(db, spec.project_id)
    target = cfg.get("remote_url")
    if target and "://" in target:
        url = urlsplit(target)
        target = urlunsplit((url.scheme, url.netloc.rsplit("@", 1)[-1], url.path, "", ""))
    elif target and not target.startswith("/") and "@" in target:
        target = target.split("@", 1)[1]
    return {"remote_url": target, **pick(cfg, "enabled remote_branch branch"),
            "credential_configured": bool(os.environ.get(cfg["token_env"])) if cfg.get("token_env") else False,
            **pick(saved, "last_status last_success_at last_attempt_at consecutive_failures")}


def project_settings(app, project):
    spec = project.spec
    cfg = effective_config(spec)
    now = time.time()
    sections = {}

    def add(section, field, value, source):
        sections.setdefault(section, {})[field] = {"value": value, "source": source, "observed_at": now}

    def policy(section, field, value):
        declared = spec.config
        for part in field.split("."):
            if not isinstance(declared, dict) or part not in declared:
                declared = None
                break
            declared = declared[part]
        source = "注册配置与默认策略" if declared is not None else "默认策略"
        add(section, field, value, source)

    for key, val in pick(project.to_dict(), "project_id provider host repository_slug default_branch adapter state updated_at").items():
        add("overview", key, val, "Core")
    policy("overview", "delivery_mode", cfg["delivery_mode"])
    proj_lang = resolve_project_summary_language(cfg)
    proj_lang_src = ("注册配置与默认策略" if any(spec.config.get(k) for k in ("summary_language", "language"))
                     else "默认策略")
    add("overview", "summary_language", proj_lang, proj_lang_src)
    linked = manifest_linked(spec)
    add("overview", "manifest_linked", linked, "Git")
    rows = [pick(r, "label prefix") for r in cfg.get("task_display_prefixes", []) if isinstance(r, dict)]
    policy("tasks", "task_display_prefixes", rows)
    policy("tasks", "milestone_views", [v.to_dict() for v in parse_milestone_views(cfg)])
    policy("tasks", "required_labels", [x for x in cfg.get("required_labels", []) if isinstance(x, str)])
    scope = asdict(resolve_path_scope_policy(cfg))
    scope.pop("protected_paths")
    shared = pick(cfg.get("tasks", {}), "shared_non_exclusive_paths")
    policy("tasks", "tasks", {**scope, "shared_non_exclusive_paths": shared.get("shared_non_exclusive_paths", [])})
    policy("tasks", "goal_catalog", pick(resolve_goal_catalog_track_policy(cfg), "enabled require_track_label require_category_label"))
    verify = cfg.get("verify", {})
    commands = [{"name": cmd.name, "paths": paths, "cwd": cmd.cwd_rel, "timeout_seconds": cmd.timeout_seconds}
                for cmd, paths in parse_commands(verify)]
    policy("verify", "verify", {"mode": "targeted", **pick(verify, "executor strategy shared_cache_key default_shared_cache_key full_timeout_seconds"),
                                "commands": commands})
    policy("verify", "protected_paths", cfg["protected_paths"])
    merge = cfg.get("merge", {})
    policy("verify", "merge", {"target_branch": spec.default_branch, "local_only": False, "strategy": "squash",
                              **pick(merge, "strategy target_branch local_only auto_merge")})
    review = cfg["review"]
    policy("review", "review.mode", review.get("mode"))
    for phase in ("pre_land", "post_land"):
        val = review[phase]
        fields = pick(val, "mode enabled executor review_scope auto_route_by_author default_author_family default_reviewers fallback_reviewers exempt_labels high_risk_paths")
        batch = acceptance_batch_policy(candidate_reviewer_config(cfg) if phase == "pre_land" else cfg)
        fields.update(pick(batch, "auto_route_by_author default_author_family allow_same_family_failover default_reviewers fallback_reviewers human_signoff_items"))
        if phase == "post_land":
            fields.update(pick(batch, "enabled review_scope"))
        profiles = set(fields["default_reviewers"] + fields["fallback_reviewers"]) | val.get("reviewers", {}).keys()
        fields["reviewers"] = {k: pick(batch["profiles"][k], "model family cli harness") for k in sorted(profiles)
                               if k in batch["profiles"]}
        policy("review", "review." + phase, fields)
    policy("review", "review.signoff", pick(review["signoff"], "default_requires_acceptance require_acceptance_max_priority require_acceptance_labels exempt_labels human_signoff_labels human_signoff_paths human_signoff_anchors auto_accept_when_goal_awarded"))
    policy("execution", "harnesses", {k: pick(v, "family aliases model timeout_sec hook_format") for k, v in cfg.get("harnesses", {}).items()})
    policy("execution", "resources", {k: pick(v, "physical_id guarantee default_mode default_ttl_seconds") for k, v in cfg.get("resources", {}).items()})
    add("execution", "schedules", [pick(s.to_dict(), "schedule_id kind interval_seconds next_run_at") for s in
                                   app.schedules.list_schedules(spec.project_id) if s.enabled], "Core")
    policy("integrations", "github_sync", pick(resolve_github_sync_policy(spec), "enabled task_authority auto_pull poll_interval_seconds auto_close_on_complete min_rate_limit_remaining"))
    add("integrations", "git_backup", backup_summary(app.db, spec), "注册配置与备份回执")
    policy("integrations", "operator_notify", resolve_operator_notify_config(cfg))
    health = app.notifications.status_summary(spec.project_id, cfg)
    add("integrations", "relay", pick(health, "status relay_last_seen_at relay_ok sending_enabled pending_count delivering_count uncertain_count failed_24h_count submitted_24h_count"), "通知回执")
    policy("patrol", "patrol", {"enabled": False, "interval_seconds": 300, "stale_acceptance_seconds": 1800,
                                "debounce_seconds": 180, **pick(cfg.get("patrol", {}), "enabled interval_seconds stale_acceptance_seconds debounce_seconds")})
    compound = resolve_compound_config(cfg)
    if compound["collect"] or compound["distill"] or compound["auto_create_governance_tasks"]:
        compound_public = {k: v for k, v in compound.items() if type(v) in (bool, float, int)}
        compound_public["solutions_dir"] = compound["solutions_dir"]
    else:
        compound_public = {
            "enabled": compound["enabled"],
            "inject_author": compound["inject_author"],
            "inject_review": compound["inject_review"],
            "solutions_dir": compound["solutions_dir"],
            "card_review_days": compound["card_review_days"],
            "collect": compound["collect"],
            "distill": compound["distill"],
        }
    compound_public["summary_language"] = resolve_compound_summary_language(cfg)
    compound_public["summary_language_override"] = compound.get("summary_language")
    policy("patrol", "compound", compound_public)
    task_dicts = [t.to_dict() for t in app.tasks.list_tasks(spec.project_id)]
    anchor_candidates = _milestone_anchor_candidates(task_dicts)
    return {"project_id": spec.project_id, "sections": sections, "expected_updated_at": project.updated_at,
            "can_apply_directly": linked is False, "milestone_anchor_candidates": anchor_candidates}


def system_overview(app, storage, capacity):
    with app.db.read() as conn:
        counts = dict(conn.execute("SELECT state,count(*) FROM operations GROUP BY state"))
        active_runners = conn.execute("SELECT count(DISTINCT worker_id) FROM execution_attempts WHERE state='running' AND lease_until>?", (time.time(),)).fetchone()[0]
    receipt = storage.get("maintenance", {}).get("terminal", {})
    prune = {**pick(receipt, "last_success_at last_failure_at duration_seconds"),
             "counts": {k: v for k, v in (receipt.get("result") or {}).items() if type(v) is int}}
    service = app.service_info or {}
    return {"service": {"uptime_seconds": int(time.monotonic() - app.started_monotonic),
                        "writer_epoch": app.db.writer_epoch(), "worker_count": service.get("workers"),
                        "standalone_worker": has_standalone_worker(app.db.path), "active_runners": active_runners,
                        "capacity": pick(capacity or {}, "active_leases used_cpu_cores max_cpu_cores used_memory_mb max_memory_mb"),
                        "operation_counts": counts, "active_ops": sum(counts.get(k, 0) for k in
                            ("queued", "running", "uncertain", "cancel_requested"))},
            "storage": {**pick(storage, "sqlite_bytes wal_bytes cas_logical_bytes cas_allocated_bytes cas_objects"),
                        "last_prune": prune if receipt else None, "core_snapshot": None,
                        "git_backups": {p.spec.project_id: backup_summary(app.db, p.spec) for p in app.projects.list()}},
            "security": {"auth_enabled": app.auth is not None, "trusted_proxy_enabled": app.proxy_access.enabled,
                         "loopback_required": app.proxy_access.enabled or app.auth is None,
                         "origin_policy": "可信代理来源白名单" if app.proxy_access.enabled else "校验浏览器同源请求"}}

