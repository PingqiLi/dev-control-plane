"""Bounded, local CLI preflight. Never invoke a prompt or echo a status response."""
import os
from pathlib import Path
import re
import shutil
import subprocess

from .builtins import _env_for_executable, resolve_codex_binary
from .commands import BASE_ENV, CommandInvocation
from .headless import AgyReviewerHarness, CodexReviewerHarness
from .http_llm import HTTPReviewer
from .presets import AuthProbe, PRESETS, find_binary

_TIMEOUT = 2
# Extract only the numeric release, even when a CLI appends account or build metadata.
_VERSION = re.compile(r"^(?:[A-Za-z][\w.-]*[ \t]+){0,4}v?(\d{1,8}(?:\.\d{1,8}){1,3})(?=\s|$|[-+])")


def _result(status, detail, hint=""):
    return {"status": status, "detail": detail, "fix_hint": hint}


def _run(binary, args):
    # Explicitly omit API keys and unrelated credentials from subprocesses.
    keys = (*BASE_ENV, "CODEX_HOME", "CLAUDE_CONFIG_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME")
    env = {key: os.environ[key] for key in keys if key in os.environ}
    return subprocess.run(
        [binary, *args], env=_env_for_executable(binary, env), stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, errors="replace", timeout=_TIMEOUT, check=False,
    )


def version_of(binary):
    try:
        proc = _run(binary, ["--version"])
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = _VERSION.match(proc.stdout.strip()) if not proc.returncode else None
    return match.group(1) if match else None


def _auth(probe, binary, allowed):
    if any(key in allowed and os.getenv(key, "").strip() for key in probe.env):
        return _result("healthy", "Credential variable present (validity unverified).")
    for file in probe.files:
        path = Path.home() / file
        if file.startswith(".local/share/") and "XDG_DATA_HOME" in allowed and os.getenv("XDG_DATA_HOME"):
            path = Path(os.environ["XDG_DATA_HOME"]) / file.removeprefix(".local/share/")
        try:
            if path.is_file() and path.stat().st_size and os.access(path, os.R_OK):
                return _result("healthy", "Local credential file present (validity unverified).")
        except OSError:
            continue
    if not probe.status_args:
        return _result("missing", "No local credential found.", probe.fix_hint)
    if not binary:
        return _result("unknown", "Login status requires the CLI.", probe.fix_hint)
    try:
        proc = _run(binary, probe.status_args)
    except subprocess.TimeoutExpired:
        return _result("unknown", "Login status timed out.", probe.fix_hint)
    except OSError:
        return _result("unknown", "Could not run login status.", probe.fix_hint)
    # Some CLIs successfully print a negative status and exit zero.
    negative = re.search(r'not (?:logged|signed) in|unauthenticated|(?:login|token|session) expired|'
                         r'"loggedIn"\s*:\s*false', proc.stdout or "", re.IGNORECASE)
    if proc.returncode == 1 or negative:
        return _result("unauthenticated", "CLI reports missing or expired login.", probe.fix_hint)
    if proc.returncode == 0:
        return _result("healthy", "CLI reports an active login.")
    return _result("unknown", "Login status unavailable.", probe.fix_hint)


def diagnose(host):
    runner = host.headless_run
    reader = getattr(runner, "reviewer", None)
    report = {"name": host.name, "family": host.family, "binary": None}
    if isinstance(reader, HTTPReviewer):
        key = reader.api_key_env
        probe = AuthProbe(f"Set {key} if the endpoint requires credentials.", (key,))
        return {**report, "auth": _auth(probe, None, probe.env), "kind": "http"}

    command = reader or getattr(runner, "writer", None)
    executable = getattr(runner, "binary", "")
    preset = PRESETS.get(host.name)
    if isinstance(command, CommandInvocation):
        if not preset or tuple(command.template) != preset.readonly_cmd:
            # Never run status/version arguments against arbitrary command templates.
            executable = executable or command.template[0]
            preset = None
    elif not isinstance(command, (AgyReviewerHarness, CodexReviewerHarness)):
        preset = None

    if executable:
        binary = shutil.which(executable)
    elif preset and host.name == "codex":
        binary = resolve_codex_binary() or find_binary(preset.binaries)
    elif preset:
        binary = find_binary(preset.binaries)
    else:
        binary = None
    if binary:
        report["binary"] = str(Path(binary).absolute())
    if preset:
        allowed = getattr(reader, "env_allowlist", preset.env_allowlist)
        auth = _auth(preset.auth, binary, allowed)
        return {**report, "auth": auth, "kind": "cli"}
    auth = _result("unknown", "No built-in authentication probe.", "Check the configured CLI login.")
    kind = "custom" if isinstance(command, CommandInvocation) or executable else "identity"
    return {**report, "auth": auth, "kind": kind}
