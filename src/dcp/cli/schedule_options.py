"""Build schedule options for the CLI."""
from ..core.errors import ValidationError
from ..core.schedules import validate_schedule_kind


def schedule_payload(args):
    validate_schedule_kind(args.kind)
    if args.kind == "patrol":
        pl = {}
        if args.idle_only:
            pl["idle_only"] = True
        if float(args.min_idle_seconds) > 0.0:
            pl["min_idle_seconds"] = float(args.min_idle_seconds)
    else:
        pl = {
            "mode": args.mode,
            "commit_sha": "HEAD",
            "idle_only": bool(args.idle_only),
            "min_idle_seconds": float(args.min_idle_seconds),
            "skip_if_head_unchanged": bool(args.skip_if_unchanged),
        }
        if args.branch is not None:
            pl["branch"] = args.branch
    if (args.window_start is None) != (args.window_end is None):
        missing = "--window-start" if args.window_start is None else "--window-end"
        raise ValidationError(f"schedule window requires {missing}")
    if args.window_start is not None:
        pl["window_hours"] = [float(args.window_start), float(args.window_end)]
        pl["timezone_offset_hours"] = float(args.tz_offset)
    return pl
