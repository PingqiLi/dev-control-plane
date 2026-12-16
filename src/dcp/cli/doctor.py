"""Inspect the checkout, registered delivery policy and its execution prerequisites."""
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from ..core.review_policy import candidate_reviewer_config, review_post_land_cfg, resolve_pre_land
from ..core.service_presence import has_standalone_worker, live_service
from ..core.verify_policy import parse_commands, verify_executor
from ..executors.acceptance_reviewer import acceptance_batch_policy, build_reviewer_command
from ..executors.reviewer_profiles import resolve_reviewer_profiles
from ..harnesses import HarnessRegistry
from ..harnesses.protocol import Harness
from ..server.proxy_access import is_loopback_host
from .client import _find_git_toplevel, _LocalAppClient, _q, _read_project_from_local_config
from .errors import BOUNDARY_ERRORS, emit_error
from .guard_session import collect_doctor_guard_warnings
from .workspace_guard import (SUPPORTED_HOOK_HOSTS, resolve_canonical_remote, get_daemon_status, inspect_hooks,
                              inspect_mirrors_health, read_local_dcp_file, resolve_primary_repo_root, _git_text,
                              _task_watch_health)


def _can_run(argv):
    try:
        return subprocess.run(argv, capture_output=True, timeout=8).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _reviewers(root, config, check, *, registry=None, reports=None, defaults=True):
    registry = registry or HarnessRegistry(config)
    reports = {} if reports is None else reports
    profiles = resolve_reviewer_profiles(config, registry=registry)
    policy = acceptance_batch_policy(config, registry=registry)
    post = review_post_land_cfg(config)
    declared = {**registry.local_reviewers, **post.get("reviewers", {})}
    selected = dict.fromkeys(policy["default_reviewers"] if defaults else ())
    selected.update(dict.fromkeys(policy["fallback_reviewers"]))
    for key, spec in declared.items():
        selected[str(spec.get("id") or key).strip()] = None
    for name in selected:
        if name in policy["disabled_reviewers"]:
            continue
        profile = profiles.get(name)
        if not profile:
            check(f"reviewer:{name}", False, "Configure a registered reviewer CLI and model.")
            continue
        host = registry.resolve(profile.cli)
        if isinstance(host, Harness) and _check_host(host, f"reviewer:{name}", check, reports):
            continue
        # Third-party capability implementations need not expose diagnostics.
        with TemporaryDirectory() as tmp:
            argv = build_reviewer_command(profile, prompt="", schema_path=Path(tmp) / "schema.json",
                                          output_file=Path(tmp) / "output.json", workdir=root)
            if argv:
                check(f"reviewer:{name}", shutil.which(argv[0]), argv[0])


def _check_host(host, label, check, reports):
    if host.name not in reports:
        reports[host.name] = host.diagnose()
    report = reports[host.name]
    if report["kind"] == "identity":
        return False
    if report["kind"] in ("cli", "custom"):
        binary = report["binary"]
        check(label, binary, binary or f"Install {host.name} or set harnesses.{host.name}.binary locally.")
    auth = report["auth"]
    check(f"{label}:auth", auth["status"] not in ("missing", "unauthenticated"), auth)
    return True


def _harness_checks(root, config, check):
    registry = HarnessRegistry(config)
    reports = {}
    for name in sorted(registry.configured_names):
        host = registry.resolve(name)
        if isinstance(host, Harness):
            _check_host(host, f"harness:{name}", check, reports)
    post = review_post_land_cfg(config)
    defaults = post.get("enabled", bool(post.get("default_reviewers")))
    if registry.local_reviewers or defaults or post.get("reviewers") or post.get("fallback_reviewers"):
        _reviewers(root, config, check, registry=registry, reports=reports, defaults=defaults)
    pre = resolve_pre_land(config)
    if pre.get("mode") in ("shadow", "gated") and pre.get("executor", "local") == "local":
        _reviewers(root, candidate_reviewer_config(config), check, registry=registry, reports=reports)


def _host_hooks_healthy(info: dict) -> bool:
    if not isinstance(info, dict) or not info.get("installed") or not info.get("covers_compact", True):
        return False
    trust = info.get("codex_trust")
    if isinstance(trust, dict) and not trust.get("trusted"):
        return False
    if not (info.get("task_watch") or {}).get("installed"):
        return False
    for key in ("task_watch", "subagent_start", "post_compact", "guard_watch"):
        slot = info.get(key)
        if not isinstance(slot, dict):
            continue
        if not slot.get("installed"):
            return False
        slot_trust = slot.get("codex_trust")
        if isinstance(slot_trust, dict) and not slot_trust.get("trusted"):
            return False
    return True


def _project_checks(root, anchor, project, args, client, check, *, mirrors=None, hooks=None):
    config = project["config"]
    verify = config.get("verify", {})
    repo_path = verify.get("repo_path")
    remote = resolve_canonical_remote(root, raw_doc=anchor, repo_path_hint=repo_path)
    branch = config.get("merge", {}).get("target_branch", project["default_branch"])
    ref = f"refs/heads/{branch}"
    res = _git_text(root, "ls-remote", "--exit-code", "--", remote, ref)
    check("canonical_ref", res.returncode == 0, res.stdout.strip() or f"{remote} {ref}: {res.stderr.strip()}")
    direct = isinstance(client, _LocalAppClient)
    on_host = direct or is_loopback_host(urlsplit(client.base_url).hostname)
    executor = verify_executor(verify)
    if on_host and project["provider"] == "local":
        authoritative = _git_text(Path(repo_path), "rev-parse", "--verify", ref) if repo_path and Path(repo_path).is_dir() else None
        check("registered_ref", authoritative and authoritative.returncode == 0 and
              authoritative.stdout.strip() == res.stdout.partition("\t")[0], f"{repo_path} {ref}")
    if on_host and executor == "local_sandbox":
        for cmd, _ in parse_commands(verify):
            exe = cmd.argv[0]
            path = root / cmd.cwd_rel / exe if "/" in exe else shutil.which(exe)
            check(f"verify:{cmd.name}", path and os.path.isfile(path) and os.access(path, os.X_OK), exe)
    if on_host and executor == "docker_host":
        check("docker", _can_run(["docker", "info"]), "Docker daemon")
    if direct and project["provider"] == "github":
        check("github_auth", client.app.github.has_token() or _can_run(["gh", "auth", "status"]),
              "GitHub token or gh authentication")
    if anchor.get("workspace_guard", {}).get("auto_ff_mirror") is True:
        daemon = get_daemon_status()
        check("mirror_daemon", daemon.get("installed") and daemon.get("loaded") is not False, daemon)
        mirror_list = inspect_mirrors_health(registry_path=getattr(args, "mirrors_file", None)) if mirrors is None else mirrors
        mirror = next((m for m in mirror_list if m.get("project_id") == project["project_id"]), None)
        if mirror is not None and mirror.get("dirty_stall"):
            check("mirror_freshness", False, mirror)
    hosts = config.get("harnesses", {})
    if hosts:
        hook_map = hooks if hooks is not None else inspect_hooks(
            config_path=getattr(args, "config", None), core_url=getattr(args, "core_url", None),
            token_env=getattr(args, "token_env", None), antigravity_config=getattr(args, "antigravity_config", None),
            codex_hooks_config=getattr(args, "codex_hooks_config", None),
            codex_toml_config=getattr(args, "codex_toml_config", None),
            claude_config=getattr(args, "claude_config", None),
        )
        for host in sorted((hosts.keys() & hook_map.keys()) - {"task_watch"}):
            ok = _host_hooks_healthy(hook_map[host])
            check(f"hook:{host}", ok, hook_map[host] if not ok else host)
    if on_host:
        _harness_checks(root, config, check)


def run(args, client, emit):
    checks = []

    def check(name, ok, detail):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    local = isinstance(client, _LocalAppClient)
    target = str(client.app.db.path) if local else client.base_url
    root = _find_git_toplevel(Path.cwd())
    check("git_repository", root is not None, str(root or Path.cwd()))
    anchor = read_local_dcp_file(resolve_primary_repo_root(root)[0]) if root else {}
    anchored = _read_project_from_local_config(Path.cwd(), root)
    pid = args.project or anchored
    check("project_anchor", bool(pid) and anchored == pid, str(anchored or "run dcp init"))
    project = None
    health = {}
    try:
        health = client.request("GET", "/health")
        check("control_plane", health.get("status") == "ok", target)
        if pid:
            project = client.request("GET", f"/v1/projects/{_q(pid)}")["project"]
    except BOUNDARY_ERRORS as exc:
        check("project_registration" if health else "control_plane", False, str(exc))
    service = live_service(client.app.db.path) if local else health.get("service", {})
    inline = local and anchor.get("land_remote") == "dcp-local"
    standalone = has_standalone_worker(client.app.db.path) if local else service.get("standalone_worker", False)
    workers = service.get("workers", 0)
    check("workers", inline or workers or standalone, {"inline": inline, "embedded": workers, "standalone": standalone})
    if project:
        check("project_registration", project["state"] == "active", project["state"])
    if root:
        for name, words in [("git_version", ["--version"]),
                            ("git_merge_tree_write_tree", ["merge-tree", "--write-tree", "HEAD", "HEAD"]),
                            ("git_user_name", ["config", "--get", "user.name"]),
                            ("git_user_email", ["config", "--get", "user.email"])]:
            res = _git_text(root, *words)
            check(name, res.returncode == 0 and res.stdout.strip(), (res.stderr or res.stdout).strip())
    reg_path = getattr(args, "mirrors_file", None)
    mirrors = inspect_mirrors_health(registry_path=reg_path)
    hooks = inspect_hooks(
        config_path=getattr(args, "config", None), core_url=getattr(args, "core_url", None),
        token_env=getattr(args, "token_env", None), antigravity_config=getattr(args, "antigravity_config", None),
        codex_hooks_config=getattr(args, "codex_hooks_config", None),
        codex_toml_config=getattr(args, "codex_toml_config", None),
        claude_config=getattr(args, "claude_config", None),
    )
    if root and project:
        try:
            _project_checks(root, anchor, project, args, client, check, mirrors=mirrors, hooks=hooks)
        except (*BOUNDARY_ERRORS, subprocess.SubprocessError) as exc:
            check("project_delivery", False, str(exc))
    report = {"ok": all(c["ok"] for c in checks), "checks": checks, "target": target,
              "warnings": [c["detail"] for c in checks if not c["ok"]]}
    from .storage_health import inspect_local_storage

    storage = inspect_local_storage(mirrors, registry_path=reg_path)
    report["local_storage"] = storage
    report["hooks"] = {k: v for k, v in hooks.items() if k != "task_watch"}
    guard_warnings = collect_doctor_guard_warnings(mirrors, hooks, SUPPORTED_HOOK_HOSTS)
    watch = _task_watch_health(config_path=getattr(args, "config", None), core_url=getattr(args, "core_url", None),
                               token_env=getattr(args, "token_env", None))
    if watch["bound"]:
        report["task_watch"] = watch
        if not watch["config_resolved"] or watch["consecutive_failures"] or watch["stale"]:
            guard_warnings.append("Current worktree task-watch binding needs attention. See task_watch diagnostics.")
    advisories = list(dict.fromkeys([*storage["warnings"], *guard_warnings]))
    if advisories:
        report["advisories"] = advisories
    if not report["ok"]:
        return emit_error("delivery_unavailable", "Required delivery checks failed", details=report)
    return emit(report)
