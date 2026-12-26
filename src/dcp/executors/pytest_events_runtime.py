"""Shared executor runtime for live pytest/xdist event capture.

Handles pytest command detection, isolated host-side plugin/event directories,
environment and Docker bind-mount wiring (outside ephemeral container tmpfs), and
post-termination CAS finalization.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Callable

from ..core.cas import ContentStore
from ..core.contracts import CheckCommand
from ..core.test_events import parse_pytest_events_dir
from .pytest_event_plugin import ENV_DISABLE, ENV_EVENTS_DIR, PLUGIN_MODULE_NAME

_PLUGIN_SOURCE_PATH = Path(__file__).resolve().with_name("pytest_event_plugin.py")
_SHELL_BINS = frozenset({"sh", "bash", "dash", "zsh"})
_PYTEST_WORD_RE = re.compile(r"(?:^|[\s;&|(/\"'])pytest(?:\s|$|[;&|)\"'])")

DOCKER_PLUGIN_MOUNT = "/dcp-pytest-plugin"
DOCKER_EVENTS_MOUNT = "/dcp-pytest-events"


def is_pytest_command(cmd: CheckCommand) -> bool:
    """Return True when ``cmd`` invokes pytest (directly, via ``-m pytest``, or shell wrapper)."""
    if cmd.env.get(ENV_DISABLE, "").strip().lower() in ("1", "true", "yes"):
        return False
    argv = cmd.argv
    if not argv:
        return False
    first_base = Path(argv[0]).name.lower()
    if first_base == "pytest" or first_base.startswith("pytest-"):
        return True
    for i, tok in enumerate(argv):
        if tok == "-m" and i + 1 < len(argv) and argv[i + 1] == "pytest":
            return True
        if tok in ("pytest", "py.test") and i > 0:
            # Handles `uv run pytest`, `poetry run pytest`, `timeout 60 pytest`, etc.
            return True
    if first_base in _SHELL_BINS:
        for i, tok in enumerate(argv):
            if tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:] and i + 1 < len(argv):
                script = argv[i + 1]
                if _PYTEST_WORD_RE.search(script):
                    return True
    return False


def _append_addopts(existing: str | None) -> str:
    flag = f"-p {PLUGIN_MODULE_NAME}"
    cur = (existing or "").strip()
    if not cur:
        return flag
    if f"-p {PLUGIN_MODULE_NAME}" in cur or f"-p{PLUGIN_MODULE_NAME}" in cur:
        return cur
    return f"{cur} {flag}"


def _append_pythonpath(existing: str | None, plugin_dir: str) -> str:
    cur = (existing or "").strip(":")
    if not cur:
        return plugin_dir
    parts = [p for p in cur.split(":") if p]
    if plugin_dir not in parts:
        parts.append(plugin_dir)
    return ":".join(parts)


class PytestEventCapture:
    """Context manager managing host-side live pytest event capture for one step."""

    def __init__(
        self,
        cmd: CheckCommand,
        *,
        parent_dir: Path | None = None,
        event_root: Path | None = None,
        preserve_on_cancel: Callable[[], bool] | None = None,
    ) -> None:
        self.cmd = cmd
        self.enabled = is_pytest_command(cmd)
        self._parent_dir = parent_dir
        self._event_root = Path(event_root) if event_root is not None else None
        self._tmpdir: tempfile.TemporaryDirectory[str] | None = None
        self._lock_fh: Any = None
        self._preserve_on_cancel = preserve_on_cancel
        self._preserve_live_dir = False
        self.plugin_dir: Path | None = None
        self.events_dir: Path | None = None

    @staticmethod
    def _chmod_quiet(path: Path, mode: int) -> None:
        try:
            os.chmod(path, mode)
        except OSError:
            pass

    def __enter__(self) -> PytestEventCapture:
        if not self.enabled:
            return self
        if self._event_root is not None:
            run_dir = self._event_root.parent
            live_root = run_dir.parent
            run_dir.mkdir(parents=True, exist_ok=True)
            if live_root.name == "live-events":
                self._chmod_quiet(live_root, 0o755)
                self._chmod_quiet(run_dir, 0o755)
            shutil.rmtree(self._event_root, ignore_errors=True)
            self._event_root.mkdir(parents=True, exist_ok=True)
            root = self._event_root
            lock_fh = (root / ".active.lock").open("a+b")
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            except Exception:
                lock_fh.close()
                raise
            self._lock_fh = lock_fh
        else:
            kwargs: dict[str, Any] = {"prefix": "dcp-ev-"}
            if self._parent_dir is not None and self._parent_dir.is_dir():
                kwargs["dir"] = str(self._parent_dir)
            self._tmpdir = tempfile.TemporaryDirectory(**kwargs)
            root = Path(self._tmpdir.name)

        try:
            plugin_dir = root / "plugin"
            events_dir = root / "events"
            plugin_dir.mkdir(mode=0o755)
            events_dir.mkdir(mode=0o777)
            # Ensure non-root container UIDs can traverse root/plugin and write into events_dir.
            for path, mode in ((root, 0o755), (plugin_dir, 0o755), (events_dir, 0o777)):
                self._chmod_quiet(path, mode)
            plugin_file = plugin_dir / f"{PLUGIN_MODULE_NAME}.py"
            plugin_file.write_text(_PLUGIN_SOURCE_PATH.read_text(encoding="utf-8"), encoding="utf-8")
            self._chmod_quiet(plugin_file, 0o644)
            if self._event_root is not None:
                meta_file = root / "meta.json"
                meta_file.write_text(
                    json.dumps(
                        {"lane": self.cmd.name, "cmd_digest": self.cmd.cmd_digest},
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                    encoding="utf-8",
                )
                self._chmod_quiet(meta_file, 0o644)
            self.plugin_dir = plugin_dir
            self.events_dir = events_dir
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._lock_fh is not None:
            try:
                fcntl.flock(self._lock_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                self._lock_fh.close()
            except OSError:
                pass
            self._lock_fh = None
        if self._event_root is not None and self.enabled and not self._preserve_live_dir:
            shutil.rmtree(self._event_root, ignore_errors=True)
            try:
                self._event_root.parent.rmdir()
            except OSError:
                pass
        if self._tmpdir is not None:
            self._tmpdir.cleanup()
            self._tmpdir = None
        self.plugin_dir = None
        self.events_dir = None

    def apply_local_env(self, env: dict[str, str]) -> None:
        """Mutate ``env`` in-place to enable live pytest event capture in local sandbox."""
        if not self.enabled or self.plugin_dir is None or self.events_dir is None:
            return
        env["PYTHONPATH"] = _append_pythonpath(env.get("PYTHONPATH"), str(self.plugin_dir))
        env["PYTEST_ADDOPTS"] = _append_addopts(env.get("PYTEST_ADDOPTS"))
        env[ENV_EVENTS_DIR] = str(self.events_dir)

    def extend_docker_argv(self, argv: list[str], *, cmd: CheckCommand, profile: str) -> None:
        """Append read-only plugin mount, writable host event dir, and env flags to ``docker run``."""
        if not self.enabled or self.plugin_dir is None or self.events_dir is None:
            return
        base_pp = cmd.env.get("PYTHONPATH")
        if base_pp is None and profile == "python":
            base_pp = "/workspace/src:/workspace"
        eff_pp = _append_pythonpath(base_pp, DOCKER_PLUGIN_MOUNT)
        eff_addopts = _append_addopts(cmd.env.get("PYTEST_ADDOPTS"))
        argv.extend(
            [
                "-v",
                f"{self.plugin_dir}:{DOCKER_PLUGIN_MOUNT}:ro",
                "-v",
                f"{self.events_dir}:{DOCKER_EVENTS_MOUNT}:rw",
                "-e",
                f"PYTHONPATH={eff_pp}",
                "-e",
                f"PYTEST_ADDOPTS={eff_addopts}",
                "-e",
                f"{ENV_EVENTS_DIR}={DOCKER_EVENTS_MOUNT}",
            ]
        )

    def finalize(
        self,
        cas: ContentStore,
        *,
        exit_code: int,
        timed_out: bool = False,
        cancelled: bool = False,
        oom_killed: bool | None = None,
    ) -> tuple[str | None, dict[str, Any] | None, int]:
        """Parse captured events after process/container termination and store redacted payload in CAS."""
        if not self.enabled or self.events_dir is None:
            return None, None, 0
        if cancelled and self._preserve_on_cancel and self._preserve_on_cancel():
            self._preserve_live_dir = True
        summary, cas_payload = parse_pytest_events_dir(
            self.events_dir,
            step_name=self.cmd.name,
            exit_code=exit_code,
            timed_out=timed_out,
            cancelled=cancelled,
            oom_killed=oom_killed,
        )
        if summary is None or cas_payload is None:
            return None, None, 0
        ref = cas.put_json(cas_payload)
        return ref.sha256, summary, ref.stored_bytes
