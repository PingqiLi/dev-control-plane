"""DCP CLI package with zero-overhead fast path for SessionStart hooks."""

from __future__ import annotations

import sys
import types
from typing import Any


def build_parser():
    from .main import build_parser as _build_parser

    return _build_parser()


def main(argv: list[str] | None = None) -> int:
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    if len(raw_argv) >= 2 and raw_argv[0] == "hook" and raw_argv[1] == "session-start":
        from .workspace_guard import run_session_start_cli

        return run_session_start_cli(raw_argv[2:])
    if len(raw_argv) >= 2 and raw_argv[0] == "hook" and raw_argv[1] == "post-compact":
        from .guard_session import run_post_compact_cli

        return run_post_compact_cli(raw_argv[2:])
    if len(raw_argv) >= 2 and raw_argv[0] == "hook" and raw_argv[1] == "guard-watch":
        from .guard_session import run_guard_watch_cli

        return run_guard_watch_cli(raw_argv[2:])
    if len(raw_argv) >= 2 and raw_argv[0] == "hook" and raw_argv[1] == "task-watch":
        from .workspace_guard import run_task_watch_cli

        return run_task_watch_cli(raw_argv[2:])
    if raw_argv[:2] == ["hook", "coord-watch"]:
        from .coord_relay import run_coord_watch_cli

        return run_coord_watch_cli(raw_argv[2:])
    from .main import main as _main

    return _main(argv)


class _CliPackageModule(types.ModuleType):
    """Preserve `dcp.cli.main` as the callable entrypoint when submodule `dcp.cli.main` is lazily imported."""

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "main" and isinstance(value, types.ModuleType):
            return
        super().__setattr__(name, value)


sys.modules[__name__].__class__ = _CliPackageModule

__all__ = ["build_parser", "main"]
