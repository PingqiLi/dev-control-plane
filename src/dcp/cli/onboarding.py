"""Initialize a local project's canonical repository, registration and checkout anchor."""
import ast
from argparse import Namespace
from typing import Any
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sys
import subprocess
import tomllib
import tempfile
from urllib.error import HTTPError

from ..core import ControlPlaneError, ProjectSpec, ValidationError
from ..core.schema import check_slug
from .client import (CliClient, _default_db_path, _find_git_toplevel, _q, _LocalAppError, _parse_csv_values,
                     _project_id_from_anchor, _resolve_project_id)
from .errors import BOUNDARY_ERRORS, emit_error
from .local_delivery import registry_path
from .quickstart import checkout_env
from .workspace_guard import (format_workspace_guard_toml_section,
                              parse_workspace_guard_config, read_local_dcp_file, register_local_mirror,
                              resolve_primary_repo_root)


def _git_text(repo, *words):
    return subprocess.run(["git", "-C", str(repo), *words], capture_output=True, text=True,
                          env={**checkout_env(), "GIT_TERMINAL_PROMPT": "0"}, timeout=60)


def git(repo, *words):
    result = _git_text(repo, *words)
    if result.returncode:
        raise ValidationError(f"git {words[0]}: {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout.strip()


def _npm_test_script(manifest):
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # Includes malformed JSON and UnicodeDecodeError.
        return None
    scripts = data.get("scripts") if isinstance(data, dict) else None
    command = scripts.get("test") if isinstance(scripts, dict) else None
    return command.strip() if isinstance(command, str) else None


def _requires_pytest(root):
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        tool = data.get("tool") if isinstance(data, dict) else None
        if isinstance(tool, dict) and "pytest" in tool:
            return True
    for directory, children, files in root.walk():
        children[:] = [
            name for name in children
            if not name.startswith(".") and name not in {"node_modules", "build", "dist", "__pycache__"}
            and not (directory / name / "pyvenv.cfg").is_file()
        ]
        if {"pytest.ini", ".pytest.ini", "conftest.py"}.intersection(files):
            return True
        for name in files:
            if not (name.startswith("test") and name.endswith(".py") or name.endswith("_test.py")):
                continue
            try:
                tree = ast.parse((directory / name).read_bytes())
            except (OSError, SyntaxError, ValueError):
                continue  # The selected runner will report collection errors.
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                    return True
                if isinstance(node, ast.ClassDef) and node.name.startswith("Test") and not node.bases:
                    return True
    return False


def detect_commands(root, override=None):
    if override:
        commands = [shlex.split(value) for value in override]
        if not all(cmd and cmd[0] for cmd in commands):
            raise ValidationError("--verify-cmd requires a command")
        return commands
    if (root / "package.json").is_file() and shutil.which("npm"):
        script = _npm_test_script(root / "package.json")
        if script and "no test specified" not in script.lower():
            return [["npm", "test"]]
    for manifest, argv in (("go.mod", ["go", "test", "./..."]), ("Cargo.toml", ["cargo", "test"])):
        if (root / manifest).is_file() and shutil.which(argv[0]):
            return [argv]
    markers = ("pyproject.toml", "setup.py", "tests", "test", "pytest.ini", ".pytest.ini", "conftest.py")
    if any((root / name).exists() for name in markers) or any(root.glob("test*.py")) or any(root.glob("*_test.py")):
        venv = root / ".venv/bin/pytest"
        pytest = str(venv) if venv.is_file() and os.access(venv, os.X_OK) else shutil.which("pytest")
        if pytest:
            return [[pytest, "-q"]]
        if _requires_pytest(root):
            return [[sys.executable, "-m", "pytest", "-q"]]
        argv = [sys.executable, "-m", "unittest", "discover"]
        for name in ("tests", "test"):
            if (root / name).is_dir():
                argv.extend(["-s", name])
                break
        return [argv]
    return []


def _canonical(root, bare, branch):
    remote = _git_text(root, "remote", "get-url", "dcp-local")
    if not remote.returncode and remote.stdout.strip() != str(bare):
        raise ValidationError(f"dcp-local already points to {remote.stdout.strip()}")
    if not bare.exists():
        bare.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=bare.parent) as tmp:
            clone = Path(tmp) / "canonical.git"
            git(root, "clone", "--bare", "--single-branch", "--branch", branch, "--no-local", "--",
                str(root), str(clone))
            git(clone, "config", "dcp.source", str(root))
            try:
                clone.rename(bare)
            except OSError:
                if not bare.is_dir():
                    raise
    if git(bare, "config", "--get", "dcp.source") != str(root):
        raise ValidationError(f"{bare} belongs to another checkout")
    git(bare, "rev-parse", "--verify", f"refs/heads/{branch}")
    if remote.returncode:
        git(root, "remote", "add", "dcp-local", str(bare))
    if git(root, "remote", "get-url", "--push", "--all", "dcp-local") != str(bare):
        raise ValidationError("dcp-local has a conflicting push URL")
    git(root, "fetch", "--quiet", "dcp-local", branch)


def initialize(args, client, emit, *, root=None, state=None):
    root = root or _find_git_toplevel(Path.cwd())
    if root is None:
        raise ValidationError("run dcp init inside a Git checkout with an initial commit")
    primary_root, _ = resolve_primary_repo_root(root)
    if primary_root != root:
        raise ValidationError(f"run dcp init from the primary repository checkout at {primary_root}")
    anchor_file = root / ".dcp.toml"
    anchor = tomllib.loads(anchor_file.read_text()) if anchor_file.is_file() else read_local_dcp_file(root)
    default_id = re.sub(r"[^a-z0-9]+", "-", root.name.lower())[:64].strip("-")
    anchored = _project_id_from_anchor(anchor)
    pid = args.project or anchored or default_id or "local-project"
    check_slug(pid, "project")
    guard = anchor.get("workspace_guard", {})
    if anchored not in (None, pid) or any(remote not in (None, "dcp-local") for remote in
                                          (anchor.get("land_remote"), guard.get("canonical_remote"))):
        raise ValidationError("existing anchor names another project or canonical remote")
    sha = git(root, "rev-parse", "--verify", "HEAD^{commit}")
    branch = anchor.get("default_branch") or _git_text(root, "symbolic-ref", "--short", "HEAD").stdout.strip()
    if not branch:
        branches = git(root, "for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines()
        origin_head = _git_text(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").stdout.strip()
        default = origin_head.removeprefix("origin/")
        if default in branches:
            branch = default
        elif len(branches) == 1:
            branch = branches[0]
        else:
            raise ValidationError("checkout the branch to use for delivery before running dcp init")
    state = state or (args.db or _default_db_path()).expanduser().resolve().parent
    bare = state / "canonical" / f"{pid}.git"
    endpoint = f"/v1/projects/{_q(pid)}"
    try:
        previous = client.request("GET", endpoint)["project"]
    except (HTTPError, _LocalAppError) as exc:
        if getattr(exc, "status", None) != 404:
            raise
        previous = None
    if previous and (previous["provider"] != "local" or previous["adapter"] != "generic.v1" or
                     previous["config"].get("verify", {}).get("repo_path") != str(bare)):
        raise ValidationError(f"project {pid} already has another canonical repository or adapter")
    config = dict(previous["config"]) if previous else {"review": {"mode": "none", "post_land": {"enabled": False}},
                                                  "merge": {"auto_merge": True, "strategy": "squash"}}
    verify = dict(config.get("verify", {}))
    previous_rows = verify.get("commands") or []
    git_only = (
        bool(previous_rows and previous_rows[0].get("name") == "git-only")
        and verify.get("strategy", "commands") == "commands"
    )
    if not previous or args.verify_cmd or git_only:
        commands = detect_commands(root, args.verify_cmd)
        rows = [{"name": f"test-{i}", "cmd": cmd} for i, cmd in enumerate(commands, 1)]
        verify["commands"] = rows or [{"name": "git-only", "cmd": ["git", "fsck", "--connectivity-only", "HEAD"]}]
    if not previous:
        verify["executor"] = "local_sandbox"
    config["verify"] = {**verify, "repo_path": str(bare)}
    header = (
        {**{k: previous[k] for k in ("host", "repository_id", "repository_slug") if k in previous},
         "id": pid, "provider": "local", "default_branch": branch, "adapter": "generic.v1"}
        if previous else {"id": pid, "provider": "local", "default_branch": branch, "adapter": "generic.v1"}
    )
    spec = ProjectSpec.from_dict({"project": header, "config": config})
    _canonical(root, bare, branch)
    # Import new commits on a rerun without bypassing delivery on an existing canonical branch.
    if _git_text(bare, "cat-file", "-e", f"{sha}^{{commit}}").returncode:
        git(bare, "fetch", "--no-tags", "--", str(root), sha)
    if previous:
        if previous["config"] != spec.config:
            client.request("PATCH", endpoint, {**spec.to_dict(), "expected_updated_at": previous["updated_at"]})
    else:
        client.request("POST", "/v1/projects", spec.to_dict())
    anchor_result = project_anchor(Namespace(**{**vars(args), "project": pid, "path": root,
                                                 "extend_anchor": True,
                                                 "canonical_remote": "dcp-local", "land_remote": "dcp-local",
                                                 "no_auto_ff_mirror": True}), client)
    if anchor_result["status"] == "exists":
        raise ValidationError("existing anchor differs from the registered project; inspect .dcp.toml")
    rows = verify.get("commands") or []
    verify_mode = (
        "git-only / no project test configured yet"
        if rows and rows[0].get("name") == "git-only"
        else "project tests"
    )
    result = {"project_id": pid, "repo_path": str(bare), "default_branch": branch, "commit_sha": sha,
              "canonical_head": git(bare, "rev-parse", f"refs/heads/{branch}"),
              "anchor": anchor_result, "land_remote": "dcp-local",
              "remote_note": "dcp-local receives staged candidates and verified deliveries. origin remains your upstream.",
              "commands": [row["cmd"] for row in rows], "verify_mode": verify_mode}
    if not args.no_verify:
        app = client.app
        try:
            run = app.verifier.run_for_project(spec, app.plugins.get(spec.adapter), aggregate_key="init",
                                               commit_sha=sha, mode="full", allow_reuse=False)
            result["verification"] = run.to_dict()
        except BOUNDARY_ERRORS as exc:
            return emit_error("verification_failed", f"Initial verification could not run: {exc}", details=result)
        finally:
            app.workspaces.drain_warm_pool()
        if run.status != "passed":
            message = f"Initial verification {run.status}"
            for step in run.steps:
                if "No module named pytest" in step.tail_excerpt:
                    message += f". Install pytest with {shlex.join([step.argv[0], '-m', 'pip', 'install', 'pytest'])}"
                elif step.argv[1:4] == ("-m", "unittest", "discover") and "Ran 0 tests" in step.tail_excerpt:
                    message += ". unittest collected zero tests; check the discovery path or supply --verify-cmd"
            return emit_error("verification_failed", message, details=result)
    return emit(result)


def project_anchor(args: Namespace, client: CliClient) -> dict:
    raw_path = getattr(args, "path", None)
    if raw_path is not None:
        p = raw_path.expanduser()
        if p.suffix.lower() == ".toml" or p.name == ".dcp.toml":
            out_path = p.resolve() if p.parent.exists() else p
            anchor_cwd = out_path.parent
        else:
            target_dir = p.resolve() if p.exists() else p
            out_path = target_dir / ".dcp.toml"
            anchor_cwd = target_dir
    else:
        cwd = Path.cwd().resolve()
        git_root = _find_git_toplevel(cwd)
        anchor_cwd = git_root if git_root is not None else cwd
        out_path = anchor_cwd / ".dcp.toml"

    pid = _resolve_project_id(args, client, cwd=anchor_cwd if anchor_cwd.exists() else None)
    resp = client.request("GET", f"/v1/projects/{_q(pid)}")
    proj_dict = resp.get("project") if isinstance(resp, dict) and isinstance(resp.get("project"), dict) else resp
    if not isinstance(proj_dict, dict):
        raise ControlPlaneError(f"unexpected project response for '{pid}'")
    default_branch = str(proj_dict.get("default_branch") or "main").strip() or "main"
    proj_cfg = proj_dict.get("config") if isinstance(proj_dict.get("config"), dict) else {}
    verify_cfg = proj_cfg.get("verify") if isinstance(proj_cfg.get("verify"), dict) else {}
    repo_path_hint = str(verify_cfg.get("repo_path") or "").strip() or None
    authority = (
        getattr(args, "task_authority", None)
        or str(proj_cfg.get("task_authority") or "dcp").strip()
        or "dcp"
    )

    explicit_wg = bool(
        getattr(args, "with_workspace_guard", False)
        or getattr(args, "canonical_remote", None) is not None
        or getattr(args, "guard_files", None) is not None
        or getattr(args, "behind_warn_commits", None) is not None
        or getattr(args, "no_auto_ff_mirror", False)
    )
    existing_doc = read_local_dcp_file(anchor_cwd) if anchor_cwd.exists() else {}
    has_existing_wg = isinstance(existing_doc.get("workspace_guard"), dict)

    content = (
        f"project = {json.dumps(pid)}\n"
        f"task_authority = {json.dumps(authority)}\n"
        f"default_branch = {json.dumps(default_branch)}\n"
    )
    land_remote = getattr(args, "land_remote", None) or existing_doc.get("land_remote")
    if land_remote:
        content += f"land_remote = {json.dumps(land_remote)}\n"
    if explicit_wg or has_existing_wg:
        base_wg = parse_workspace_guard_config(existing_doc, default_branch=default_branch)
        # Only user-declared remote names belong in the shared project anchor.
        guard = existing_doc["workspace_guard"] if has_existing_wg else {}
        base_wg["canonical_remote"] = getattr(args, "canonical_remote", None) or guard.get("canonical_remote")
        if getattr(args, "guard_files", None) is not None:
            base_wg["guard_files"] = _parse_csv_values(args.guard_files)
        if getattr(args, "behind_warn_commits", None) is not None:
            base_wg["behind_warn_commits"] = max(1, int(args.behind_warn_commits))
        if getattr(args, "no_auto_ff_mirror", False):
            base_wg["auto_ff_mirror"] = False
        content += format_workspace_guard_toml_section(base_wg)

    def _maybe_register_mirror() -> dict[str, Any] | None:
        if bool(getattr(args, "no_register_mirror", False)):
            return None
        if not anchor_cwd.exists() or not (anchor_cwd / ".git").exists():
            return None
        return register_local_mirror(
            pid,
            anchor_cwd,
            canonical_remote=getattr(args, "canonical_remote", None),
            main_branch=default_branch,
            guard_files=_parse_csv_values(args.guard_files) if getattr(args, "guard_files", None) else None,
            behind_warn_commits=getattr(args, "behind_warn_commits", None),
            auto_ff_mirror=(False if getattr(args, "no_auto_ff_mirror", False) else None),
            repo_path_hint=repo_path_hint,
            registry_path=registry_path(args),
        )

    existed = out_path.exists()
    original = out_path.read_text(encoding="utf-8") if existed else ""
    extend = existed and getattr(args, "extend_anchor", False)
    if extend:
        # Preserve comments, custom sections and compatible project anchors on re-init.
        fields = {"task_authority": authority, "default_branch": default_branch, "land_remote": land_remote}
        if not ("project_id" in existing_doc or "project" in existing_doc):
            fields["project"] = pid
        additions = "".join(f"{key} = {json.dumps(value)}\n" for key, value in fields.items() if key not in existing_doc)
        content = additions + original
        if not has_existing_wg:
            content = content.rstrip() + "\n" + format_workspace_guard_toml_section(base_wg)
        tomllib.loads(content)
    unchanged = existed and original == content
    result = {"path": str(out_path), "project_id": pid, "task_authority": authority,
              "default_branch": default_branch, "written": False, "status": "unchanged"}
    if not unchanged:
        if existed and not extend and not getattr(args, "force", False):
            return {**result, "status": "exists", "message": f"{out_path} already exists; pass --force to overwrite"}
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=out_path.parent) as scratch:
            candidate = Path(scratch) / ".dcp.toml"
            candidate.write_text(content, encoding="utf-8")
            if existed:
                shutil.copymode(out_path, candidate)
            candidate.replace(out_path)
        result.update(written=True, status="overwritten" if existed else "created")
    mirror = _maybe_register_mirror()
    if mirror is not None:
        result.update(mirror=mirror["mirror"], mirrors_registry=mirror["registry_path"])
    return result
