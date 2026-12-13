"""Watch hook arguments shared by the lightweight entry points and CLI help."""
import argparse
from pathlib import Path


def add_watch_options(parser, action):
    if action == "coord-watch":
        parser.add_argument("--host", "--harness", dest="host")
        parser.add_argument("--project")
        parser.add_argument("--db", type=Path, default=argparse.SUPPRESS)
        parser.add_argument("--timeout", type=float, default=1.0)
    else:
        from .workspace_guard import DEFAULT_TASK_WATCH_CACHE_SECONDS, DEFAULT_TASK_WATCH_TIMEOUT_SECONDS
        parser.add_argument("--host")
        parser.add_argument("--cache-seconds", type=float, default=DEFAULT_TASK_WATCH_CACHE_SECONDS)
        parser.add_argument("--timeout", type=float, default=DEFAULT_TASK_WATCH_TIMEOUT_SECONDS)
        parser.add_argument("--remind-cooldown", type=float)
    parser.add_argument("--config", type=Path, default=argparse.SUPPRESS)
    parser.add_argument("--core-url", default=argparse.SUPPRESS)
    parser.add_argument("--token-env", default=argparse.SUPPRESS)


def parse_watch(action, argv):
    class WatchParser(argparse.ArgumentParser):
        def error(self, message):
            from .errors import emit_error
            emit_error("usage_error", message)
            self.exit(2)

    parser = WatchParser(prog=f"dcp hook {action}")
    parser.set_defaults(config=None, core_url=None, token_env=None, db=None)
    add_watch_options(parser, action)
    args = parser.parse_args(argv)
    if sum(getattr(args, flag, None) is not None for flag in ("db", "config", "core_url")) > 1:
        parser.error("choose one target: --db, --config or --core-url")
    return args


def watch_argv(args):
    names = ["host", "config", "core_url", "token_env", "timeout"]
    names.extend(("project", "db") if args.action == "coord-watch" else ("cache_seconds", "remind_cooldown"))
    return [word for name in names if getattr(args, name, None) is not None
            for word in ("--" + name.replace("_", "-"), str(getattr(args, name)))]
