"""Unified CLI transport adapter (remote HTTP + local in-process dispatch) and project resolution."""

from __future__ import annotations

import argparse
from copy import copy
import json
import os
import subprocess
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote, urlsplit

from ..core import ControlPlaneError, ValidationError
from ..core.schema import load_config_file
from ..server import ControlPlaneApp, CoreHttpClient
from ..server.http import parse_query
from .errors import UsageError

_COORD_COMMANDS = frozenset({"msg", "res", "coord"})
_REMOTE_ELIGIBLE_COMMANDS = frozenset(
    {"project", "demo", "doctor", "operations", "status", "guide", "pr", "verify", "schedule", "deliver", "land", "task", "acceptance", "patrol", "compound", "recover", "notify", "failures"}
) | _COORD_COMMANDS

_PROJECT_REQUIRED_MSG = (
    "project is required: pass --project <id>, set DCP_PROJECT, "
    "add .dcp.toml, or run inside a registered git repository"
)


def _q(seg: str) -> str:
    return quote(str(seg), safe="")


def _parse_csv_values(raw_values: list[str] | None) -> list[str]:
    out: list[str] = []
    for item in raw_values or []:
        for part in str(item).replace("，", ",").split(","):
            s = part.strip()
            if s and s not in out:
                out.append(s)
    return out


class CliClient(Protocol):
    """Common request interface shared by CoreHttpClient (remote) and _LocalAppClient (local)."""

    def request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any: ...


def project_harness_registry(client, project_id):
    from ..harnesses import HarnessRegistry

    # Even locally stored project metadata must pass registry manifest validation.
    if isinstance(client, _LocalAppClient):
        config = client.app.projects.get(project_id).spec.config
    else:
        try:
            rows = client.request("GET", f"/v1/projects/{_q(project_id)}/harnesses")["harnesses"]
            safe = ("family", "model", "aliases", "session_env", "hook_format")
            config = {"harnesses": {row["name"]: {k: row[k] for k in safe if k in row} for row in rows}}
            return HarnessRegistry(config)
        except (ControlPlaneError, OSError, ValueError, TypeError, KeyError):
            config = None
    return HarnessRegistry(config)


def _with_request_timeout(client: CliClient, seconds: float) -> CliClient:
    """Cap a single remote poll without changing the transport for subsequent calls."""
    if isinstance(client, CoreHttpClient) and seconds < client.timeout:
        poll = copy(client)
        poll.timeout = seconds
        return poll
    return client


class InvalidResponse(ControlPlaneError):
    code = "invalid_response"
    http_status = None


class _HttpClient(CoreHttpClient):
    """All CLI endpoints return a JSON object on success."""

    def request(self, method, path, payload=None, *, timeout=None):
        try:
            if timeout is None:
                result = super().request(method, path, payload)
            else:
                result = super().request(method, path, payload, timeout=timeout)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise InvalidResponse(f"Expected a JSON object from {method} {path}: {exc}") from exc
        if not isinstance(result, dict):
            raise InvalidResponse(f"Expected a JSON object from {method} {path}")
        return result


class _LocalAppError(ControlPlaneError):
    """Error raised by _LocalAppClient when ControlPlaneApp.dispatch returns status >= 400."""

    def __init__(self, status: int, body: Any) -> None:
        self.status = status
        self.body = body
        if isinstance(body, dict):
            code = str(body.get("error") or f"http_{status}")
            msg = str(body.get("message") or body)
        else:
            code = f"http_{status}"
            msg = str(body)
        super().__init__(msg)
        self.code = code
        self.http_status = status


class _LocalAppClient:
    """In-process adapter exposing the same .request(method, path, payload) API as CoreHttpClient."""

    is_local: bool = True

    def __init__(self, app: ControlPlaneApp) -> None:
        self.app = app

    def request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        parts = urlsplit(path)
        query = parse_query(parts.query, keep_blank_values=True)
        raw_body = (
            json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
            if payload is not None
            else b""
        )
        resp = self.app.dispatch(method, parts.path, raw_body=raw_body, query=query)
        if resp.status >= 400:
            raise _LocalAppError(resp.status, resp.body)
        return resp.body


def _default_db_path() -> Path:
    return Path.home() / ".local/state/dcp/state.sqlite3"


def _default_client_config_path() -> Path | None:
    path = Path.home() / ".config/dcp/client.toml"
    if path.is_file():
        return path
    return None


def _check_origin(origin, source):
    try:
        parts = urlsplit(origin)
        valid = parts.scheme in ("http", "https") and parts.hostname and parts.port != 0
    except ValueError:
        valid = False
    if not valid:
        raise ValidationError(f"invalid {source}: expected an HTTP(S) URL")


def _load_client_from_config(config_path: Path, *, explicit: bool = True) -> CoreHttpClient | None:
    try:
        cfg = load_config_file(config_path.expanduser())
    except (OSError, RuntimeError, ValueError, ControlPlaneError) as exc:
        raise ValidationError(f"invalid client config {config_path}: {exc}") from exc
    origin = cfg.get("core_url") or cfg.get("origin")
    if not origin and not explicit:
        return None
    if not isinstance(origin, str) or not origin.strip():
        raise ValidationError(f"client config {config_path} requires core_url or origin")
    origin = origin.strip()
    _check_origin(origin, f"core_url or origin in {config_path}")
    token_env = cfg.get("token_env") or cfg.get("token_env_ref")
    token = os.environ.get(str(token_env)) if token_env else None
    if not token and cfg.get("token_file"):
        tf = Path(str(cfg["token_file"])).expanduser()
        if tf.is_file():
            token = tf.read_text(encoding="utf-8").strip() or None
    client = _HttpClient(str(origin), token=token)
    if token_env:
        client.token_env = str(token_env)  # type: ignore[attr-defined]
    return client


# Subcommands inherit their command's target mode unless an action below overrides it.
_COMMAND_MODES = {
    **dict.fromkeys(_REMOTE_ELIGIBLE_COMMANDS, "remote_capable"),
    **dict.fromkeys(("runner",), "remote_only"),
    **dict.fromkeys(("serve", "up", "init", "worker", "backup"), "local_db_only"),
    **dict.fromkeys(("worktree", "mirror", "hook", "restore", "harness", "agent"), "local_tool"),
}
_ACTION_MODES = {
    ("project", "lint"): "local_tool",
    ("recover", "expire-leases"): "local_db_only",
    ("recover", "prune"): "local_db_only",
    **{("coord", action): "local_tool" for action in ("install-hooks", "uninstall-hooks", "doctor", "setup-sidecar", "install-service")},
    ("mirror", "sync"): "remote_only",
    ("worktree", "create"): "remote_capable",
    ("worktree", "gc"): "remote_capable",
    ("hook", "coord-watch"): "remote_capable",
    **{("hook", action): "remote_only" for action in ("status", "inspect", "task-watch")},
}


def connection_mode(args: argparse.Namespace) -> str:
    return _ACTION_MODES.get((args.command, getattr(args, "action", None)), _COMMAND_MODES[args.command])


def _implicit_remote_target() -> bool:
    if os.environ.get("DCP_CONFIG"):
        return True
    config = _default_client_config_path()
    if config is None:
        return False
    profile = load_config_file(config)
    return bool(profile.get("core_url") or profile.get("origin"))


def validate_connection_target(args: argparse.Namespace) -> str:
    explicit = [name for name in ("db", "core_url", "config") if getattr(args, name, None) is not None]
    if len(explicit) > 1:
        raise UsageError("choose a single connection target: --db, --core-url or --config")
    mode = connection_mode(args)
    if mode == "remote_only" and "db" in explicit:
        raise UsageError("--db is not supported for this command; use a remote client profile or --core-url")
    remote = "core_url" in explicit or "config" in explicit
    # Service installation is local, but its program arguments select the relay's Core.
    installs_relay = args.command == "coord" and args.action in ("setup-sidecar", "install-service")
    if mode == "local_tool" and remote and not installs_relay:
        raise UsageError("local-only command: remove --core-url or --config")
    if mode == "local_db_only" and (remote or ("db" not in explicit and _implicit_remote_target())):
        message = "local-only command: select the local database with --db instead of a remote target"
        if args.command == "recover" and args.action == "prune":
            message += "; remote maintenance uses POST /v1/maintenance/prune"
        raise UsageError(message)
    return mode


def _resolve_remote_client(args: argparse.Namespace) -> CoreHttpClient | None:
    mode = validate_connection_target(args)
    if mode not in ("remote_capable", "remote_only") or getattr(args, "db", None) is not None:
        return None
    if getattr(args, "config", None):
        return _load_client_from_config(args.config)
    if getattr(args, "core_url", None) is not None:
        _check_origin(args.core_url, "--core-url")
        tok_env = getattr(args, "token_env", None)
        token = os.environ.get(tok_env) if tok_env else None
        client = _HttpClient(args.core_url, token=token)
        if tok_env:
            client.token_env = str(tok_env)  # type: ignore[attr-defined]
        return client
    env_cfg = os.environ.get("DCP_CONFIG")
    if env_cfg:
        return _load_client_from_config(Path(env_cfg))
    default_cfg = _default_client_config_path()
    if default_cfg is not None:
        return _load_client_from_config(default_cfg, explicit=False)
    return None


def _find_git_toplevel(cwd: Path) -> Path | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    top = proc.stdout.strip()
    return Path(top).resolve() if top else None


def _project_id_from_anchor(anchor: dict) -> str | None:
    value = anchor.get("project_id")
    if not isinstance(value, str) or not value.strip():
        value = anchor.get("project")
        if isinstance(value, dict):
            value = value.get("id") or value.get("project_id")
    return value.strip() if isinstance(value, str) and value.strip() else None


def _read_project_from_local_config(cwd: Path, git_root: Path | None) -> str | None:
    cur = cwd
    while True:
        for fname in (".dcp.toml", ".dcp.json"):
            cand = cur / fname
            if not cand.is_file():
                continue
            try:
                cfg = load_config_file(cand)
            except Exception as exc:
                raise ValidationError(f"failed to parse {cand}: {exc}") from exc
            if isinstance(cfg, dict):
                project_id = _project_id_from_anchor(cfg)
                if project_id:
                    return project_id
        if git_root is not None and cur == git_root:
            break
        if cur.parent == cur:
            break
        cur = cur.parent
    if git_root and (git_root / ".git").is_file():
        from .workspace_guard import resolve_primary_repo_root
        primary, linked = resolve_primary_repo_root(git_root)
        if linked and primary != git_root:
            return _read_project_from_local_config(primary, primary)
    return None


def _normalize_repo_path(raw: str) -> str:
    s = raw.strip().rstrip("/")
    if s.lower().endswith(".git"):
        s = s[:-4]
    return s.lower()


def _parse_remote_url(url: str, git_root: Path) -> tuple[set[str], set[str], set[str]]:
    slugs: set[str] = set()
    paths: set[str] = set()
    basenames: set[str] = set()
    raw = url.strip()
    if not raw:
        return slugs, paths, basenames

    if "://" in raw:
        parts = urlsplit(raw)
        scheme = parts.scheme.lower()
        norm_path = _normalize_repo_path(parts.path)
        segs = [s for s in norm_path.split("/") if s]
        if scheme == "file":
            paths.add(norm_path)
            try:
                p = Path(parts.path)
                if p.exists():
                    paths.add(_normalize_repo_path(str(p.resolve())))
            except OSError:
                pass
        else:
            if len(segs) >= 2:
                slugs.add(f"{segs[-2]}/{segs[-1]}")
            if norm_path.startswith("/") and len(segs) >= 3:
                paths.add(norm_path)
        if segs:
            basenames.add(segs[-1])
        return slugs, paths, basenames

    # SCP-style remote: [user@]host:path (colon appears before any slash, and not Windows drive / relative path)
    colon_idx = raw.find(":")
    slash_idx = raw.find("/")
    if colon_idx > 0 and (slash_idx == -1 or colon_idx < slash_idx) and not raw.startswith(("/", ".")):
        path_part = raw[colon_idx + 1 :]
        norm_path = _normalize_repo_path(path_part)
        segs = [s for s in norm_path.split("/") if s]
        if path_part.startswith("/"):
            paths.add(norm_path)
        elif len(segs) >= 2:
            slugs.add(f"{segs[-2]}/{segs[-1]}")
        if segs:
            basenames.add(segs[-1])
        return slugs, paths, basenames

    # Local filesystem remote path
    paths.add(_normalize_repo_path(raw))
    p = Path(raw)
    if not p.is_absolute():
        p = git_root / p
    try:
        resolved = p.resolve()
    except OSError:
        resolved = p
    norm_res = _normalize_repo_path(str(resolved))
    paths.add(norm_res)
    segs = [s for s in norm_res.split("/") if s]
    if segs:
        basenames.add(segs[-1])
    return slugs, paths, basenames


def _extract_git_remote_hints(git_root: Path) -> tuple[set[str], set[str], set[str]]:
    slugs: set[str] = set()
    paths: set[str] = set()
    basenames: set[str] = set()
    try:
        proc = subprocess.run(
            ["git", "-C", str(git_root), "remote", "-v"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return slugs, paths, basenames
    if proc.returncode != 0:
        return slugs, paths, basenames
    for line in proc.stdout.splitlines():
        fields = line.strip().split()
        if len(fields) < 2:
            continue
        s, p, b = _parse_remote_url(fields[1], git_root)
        slugs.update(s)
        paths.update(p)
        basenames.update(b)
    return slugs, paths, basenames


def _match_project_from_git_remotes(git_root: Path, client: CliClient) -> str | None:
    remote_slugs, remote_paths, remote_basenames = _extract_git_remote_hints(git_root)
    if not (remote_slugs or remote_paths or remote_basenames):
        return None
    resp = client.request("GET", "/v1/projects")
    projects = resp.get("projects") if isinstance(resp, dict) else None
    if not isinstance(projects, list) or not projects:
        return None

    strong: list[str] = []
    weak: list[str] = []
    for proj in projects:
        if not isinstance(proj, dict):
            continue
        pid = str(proj.get("project_id") or "").strip()
        if not pid:
            continue
        slug = str(proj.get("repository_slug") or "").strip().lower()
        slug_base = slug.rsplit("/", 1)[-1] if slug else ""
        cfg = proj.get("config") if isinstance(proj.get("config"), dict) else {}
        verify_cfg = cfg.get("verify") if isinstance(cfg.get("verify"), dict) else {}
        raw_repo_path = str(verify_cfg.get("repo_path") or "").strip()
        repo_path_norms: set[str] = set()
        repo_base = ""
        if raw_repo_path:
            norm = _normalize_repo_path(raw_repo_path)
            repo_path_norms.add(norm)
            segs = [s for s in norm.split("/") if s]
            if segs:
                repo_base = segs[-1]
            try:
                rp = Path(raw_repo_path)
                if rp.exists():
                    repo_path_norms.add(_normalize_repo_path(str(rp.resolve())))
            except OSError:
                pass

        if (slug and slug in remote_slugs) or bool(repo_path_norms & remote_paths):
            strong.append(pid)
        elif (
            pid.lower() in remote_basenames
            or (slug_base and slug_base in remote_basenames)
            or (repo_base and repo_base in remote_basenames)
        ):
            weak.append(pid)

    for candidates in (strong, weak):
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            raise ValidationError(
                f"ambiguous project match from git remotes ({', '.join(sorted(candidates))}): "
                "pass --project <id> or set DCP_PROJECT"
            )
    return None


def _resolve_optional_project_id(args: argparse.Namespace, client: CliClient, *, cwd: Path | None = None) -> str | None:
    """Resolve target project_id or None: --project > DCP_PROJECT > .dcp.toml/.dcp.json > git remote match."""
    explicit = str(getattr(args, "project", None) or getattr(args, "project_id", None) or "").strip()
    if explicit:
        return explicit

    env_proj = os.environ.get("DCP_PROJECT", "").strip()
    if env_proj:
        return env_proj

    base_cwd = cwd.resolve() if cwd is not None else Path.cwd().resolve()
    git_root = _find_git_toplevel(base_cwd)

    cfg_proj = _read_project_from_local_config(base_cwd, git_root)
    if cfg_proj:
        return cfg_proj

    if git_root is not None:
        return _match_project_from_git_remotes(git_root, client)

    return None


def _resolve_project_id(args: argparse.Namespace, client: CliClient, *, cwd: Path | None = None) -> str:
    """Resolve target project_id: --project > DCP_PROJECT > .dcp.toml/.dcp.json > git remote match."""
    pid = _resolve_optional_project_id(args, client, cwd=cwd)
    if pid:
        return pid
    raise ValidationError(_PROJECT_REQUIRED_MSG)
