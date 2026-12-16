"""Install and supervise the local coordination relay under a per-user service manager."""

import math
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from ..harnesses.hook_files import _update_config
from .workspace_guard import resolve_dcp_command


SIDECAR_NAME = "dcp-coord-relay"


def relay_argv(*, harness=None, host_id=None, poll_seconds=3, allow_headless_resume=False,
               dcp_bin=None, client_args=()):
    if not math.isfinite(poll_seconds) or poll_seconds <= 0:
        raise ValueError("poll_seconds must be finite and positive")
    if harness is not None:
        from ..harnesses.registry import default_harness_registry
        harness = harness.strip()
        if not harness:
            raise ValueError("harness must be nonempty")
        harness = default_harness_registry().for_identity(harness).name
    if host_id is not None:
        host_id = host_id.strip()
        if not host_id:
            raise ValueError("host_id must be nonempty")
    argv = [*resolve_dcp_command(dcp_bin), *client_args, "coord", "relay"]
    for flag, value in (("--host-id", host_id), ("--harness", harness)):
        if value:
            argv.extend((flag, value))
    argv.extend(("--poll-seconds", f"{poll_seconds:g}"))
    if allow_headless_resume:
        argv.append("--allow-headless-resume")
    if any(not arg.isprintable() for arg in argv):
        raise ValueError("invalid control character in service arguments")
    return argv


def _manager(*argv, check=True):
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"cannot run {argv[0]}: {exc}") from exc
    if check and result.returncode:
        raise ValueError(f"{argv[0]} {argv[1]} failed: {result.stderr.strip()}")
    return result.returncode


def _systemd_arg(arg):
    escaped = arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f'"{escaped}"'


def _replace_file(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(data)
            tmp.flush()
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def setup_antigravity_sidecar(
    *,
    dcp_bin: str | None = None,
    sidecars_dir: Path | None = None,
    config_path: Path | None = None,
    poll_seconds: float = 3.0,
    enable: bool = True, host_id=None, allow_headless_resume=False, client_args=(),
    harness: str | None = None,
) -> dict[str, Any]:
    base = Path.home() / ".gemini/config"
    path = (sidecars_dir or base / "sidecars") / SIDECAR_NAME / "sidecar.json"
    config_path = config_path or base / "config.json"
    executable, *args = relay_argv(harness=harness, host_id=host_id, poll_seconds=poll_seconds,
                                   allow_headless_resume=allow_headless_resume, dcp_bin=dcp_bin, client_args=client_args)
    manifest = {
        "command": executable,
        "args": args,
    }

    def set_command(data):
        if "builtin" not in data and all(data.get(key) == value for key, value in manifest.items()):
            return False
        data.pop("builtin", None)
        data.update(manifest)
        return True

    def set_enabled(data):
        sidecars = data.get("sidecars")
        if not isinstance(sidecars, dict):
            sidecars = {}
            data["sidecars"] = sidecars
        settings = sidecars.get(SIDECAR_NAME)
        if not isinstance(settings, dict):
            settings = {}
            sidecars[SIDECAR_NAME] = settings
        if settings.get("enabled") is enable:
            return False
        settings["enabled"] = enable
        return True

    changed = _update_config(path, set_command)
    enabled_changed = _update_config(config_path, set_enabled)
    return {
        "sidecar_path": str(path),
        "config_path": str(config_path),
        "enabled": enable,
        "scope": args[args.index("--harness") + 1] if "--harness" in args else "all",
        "changed": changed or enabled_changed,
    }


def install_service(*, backend="auto", uninstall=False, dry_run=False, enable=True, **options):
    if backend == "auto":
        backend = {"darwin": "launchd", "linux": "systemd"}.get(sys.platform)
    argv = relay_argv(**options)
    label = "io.dev-control-plane.coord-relay"
    if backend == "antigravity-sidecar":
        base = Path.home() / ".gemini/config"
        path = base / "sidecars" / SIDECAR_NAME / "sidecar.json"
        config = base / "config.json"
        result = dict(backend=backend, path=str(path), program_arguments=argv, uninstall=uninstall)
        if dry_run:
            return dict(result, dry_run=True)
        if uninstall:
            def remove_entry(data):
                sidecars = data.get("sidecars")
                return isinstance(sidecars, dict) and sidecars.pop(SIDECAR_NAME, None) is not None

            changed = config.exists() and _update_config(config, remove_entry)
            existed = path.exists()
            path.unlink(missing_ok=True)
            return dict(result, changed=changed or existed)
        return {**result, **setup_antigravity_sidecar(enable=enable, **options)}

    if backend == "launchd":
        path = Path.home() / "Library/LaunchAgents" / (label + ".plist")
        import plistlib
        data = plistlib.dumps(dict(Label=label, ProgramArguments=argv, RunAtLoad=True, KeepAlive=True))
    elif backend == "systemd":
        path = Path.home() / ".config/systemd/user/dcp-coord-relay.service"
        cmd = " ".join(_systemd_arg(a) for a in argv)
        data = (f"[Unit]\nDescription=DCP coordination relay\n\n[Service]\nExecStart={cmd}\n"
                "Restart=always\nRestartSec=3\n\n[Install]\nWantedBy=default.target\n").encode()
    else:
        raise ValueError("select a supported service backend")

    result = dict(backend=backend, path=str(path), program_arguments=argv, uninstall=uninstall)
    if dry_run:
        return dict(result, dry_run=True, manifest=data.decode())
    changed = path.exists() if uninstall else not path.exists() or path.read_bytes() != data
    if not uninstall and changed:
        _replace_file(path, data)
    if backend == "launchd":
        domain = f"gui/{os.getuid()}"
        service = f"{domain}/{label}"
        loaded = _manager("launchctl", "print", service, check=False) == 0
        if loaded and (changed or uninstall):
            _manager("launchctl", "bootout", service)
        if not uninstall and (changed or not loaded):
            _manager("launchctl", "bootstrap", domain, str(path))
    elif uninstall:
        if path.exists():
            _manager("systemctl", "--user", "disable", "--now", path.name)
    else:
        _manager("systemctl", "--user", "daemon-reload")
        _manager("systemctl", "--user", "enable", path.name)
        _manager("systemctl", "--user", "restart" if changed else "start", path.name)
    if uninstall:
        path.unlink(missing_ok=True)
        if backend == "systemd":
            _manager("systemctl", "--user", "daemon-reload")
    return dict(result, changed=changed)
