"""Detached zero-daemon background worker for a single `dcp agent call --bg` run."""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import sys
import threading
import time
from typing import Any

from ..core.errors import ValidationError
from .caller import resolve_agent_target
from .permissions import PERMISSION_LEVELS
from .registry import HarnessRegistry
from .runs import finalize_run, read_meta, update_meta

_FALLBACK_TRIGGERS = (
    "cli_unavailable",
    "cli launch failed",
    "authentication",
    "not authenticated",
    "quota",
    "rate limit",
    "not recognized as a known model",
)


def _can_fallback(result: dict[str, Any]) -> bool:
    if result.get("ok") or result.get("uncertain") or result.get("cancelled"):
        return False
    if result.get("error_code") == "tool_permission_denied":
        return False
    err = str(result.get("error") or "").casefold()
    return any(tok in err for tok in _FALLBACK_TRIGGERS)


def execute_run_dir(run_dir: Path, *, cancel_event: threading.Event | None = None) -> dict[str, Any]:
    """Execute a prepared run directory to completion and persist its final receipt."""
    started = time.monotonic()
    meta = read_meta(run_dir)
    req_path = run_dir / "request.json"
    if meta is None or not req_path.is_file():
        raise ValidationError(f"incomplete run directory: {run_dir}")
    req = json.loads(req_path.read_text(encoding="utf-8"))
    registry = HarnessRegistry()
    host = registry.resolve(meta["harness"])
    workdir = Path(meta["workdir"])
    perm = meta.get("permission") or {}
    effective = perm.get("effective", "workspace_dev")
    ceiling = perm.get("ceiling", effective)

    def _invoke(target_host, target_model: str | None, target_effort: str, target_ceiling: str):
        return target_host.headless_run.run(
            permission=effective,
            clamp_permission=bool(req.get("clamp_permission")),
            prompt=req["prompt"],
            workdir=workdir,
            model=target_model or None,
            effort=target_effort,
            session_id=req.get("resume_session_id") or "",
            force_sandbox=bool(meta.get("sandbox")),
            timeout_sec=req.get("timeout_sec"),
            json_schema=req.get("json_schema"),
            ceiling_override=target_ceiling,
            disable_dcp_config=True,
            extra_env=req.get("extra_env"),
            cancel_event=cancel_event,
        )

    raw = _invoke(host, meta.get("model"), meta.get("effort", ""), ceiling)
    chosen_harness = meta["harness"]
    chosen_model = meta.get("model", "")
    chosen_effort = meta.get("effort", "")
    chosen_source = meta.get("target_source", "explicit")
    fallback_from: str | None = None

    if req.get("allow_fallback") and req.get("fallbacks") and _can_fallback(raw):
        for fb_spec in req["fallbacks"]:
            try:
                fb_target = resolve_agent_target(registry, target=fb_spec, effort=chosen_effort or None)
                fb_ceiling = ceiling
                if fb_target.explicit_ceiling and PERMISSION_LEVELS[fb_target.explicit_ceiling] < PERMISSION_LEVELS[fb_ceiling]:
                    fb_ceiling = fb_target.explicit_ceiling
                fb_host = registry.resolve(fb_target.harness)
                fb_raw = _invoke(fb_host, fb_target.model, fb_target.effort, fb_ceiling)
            except ValidationError:
                continue
            fallback_from = f"{chosen_harness}:{chosen_model}"
            chosen_harness = fb_target.harness
            chosen_model = fb_target.model
            chosen_effort = fb_target.effort
            chosen_source = fb_target.source
            raw = fb_raw
            if fb_raw.get("ok") or not _can_fallback(fb_raw):
                break

    receipt: dict[str, Any] = {
        "ok": bool(raw.get("ok")),
        "cancelled": bool(raw.get("cancelled")),
        "harness": chosen_harness,
        "model": chosen_model,
        "effort": chosen_effort,
        "target_source": chosen_source,
        "profile": meta.get("profile"),
        "workdir": str(workdir),
        "sandbox": bool(meta.get("sandbox")),
        "depth": meta.get("depth", 1),
        "permission": perm,
        "session_id": raw.get("session_id"),
        "response": raw.get("response", ""),
        "structured_output": raw.get("structured_output"),
        "denied_actions": raw.get("denied_actions") or [],
        "usage": raw.get("usage"),
        "elapsed_s": raw.get("elapsed_s", round(time.monotonic() - started, 2)),
        "exit_code": raw.get("returncode"),
        "uncertain": bool(raw.get("uncertain")),
        "error_code": raw.get("error_code"),
        "error": raw.get("error"),
    }
    if fallback_from:
        receipt["fallback_from"] = fallback_from
    if meta.get("parent_run_id"):
        receipt["parent_run_id"] = meta["parent_run_id"]
    return finalize_run(run_dir, receipt)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python -m dcp.harnesses.run_worker <run_dir>", file=sys.stderr)
        return 2
    run_dir = Path(args[0]).expanduser().resolve()
    cancel_event = threading.Event()

    def _on_term(_signum, _frame):
        cancel_event.set()

    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)

    try:
        update_meta(run_dir, {"pid": os.getpid(), "pgid": os.getpgid(0), "started_at": time.time()})
        execute_run_dir(run_dir, cancel_event=cancel_event)
        return 0
    except Exception as exc:
        meta = read_meta(run_dir) or {}
        finalize_run(
            run_dir,
            {
                "ok": False,
                "state": "cancelled" if cancel_event.is_set() else "failed",
                "cancelled": cancel_event.is_set(),
                "harness": meta.get("harness"),
                "model": meta.get("model"),
                "effort": meta.get("effort", ""),
                "target_source": meta.get("target_source"),
                "profile": meta.get("profile"),
                "workdir": meta.get("workdir"),
                "sandbox": bool(meta.get("sandbox")),
                "depth": meta.get("depth", 1),
                "permission": meta.get("permission"),
                "session_id": meta.get("session_id"),
                "response": "",
                "structured_output": None,
                "denied_actions": [],
                "usage": None,
                "elapsed_s": 0.0,
                "exit_code": None,
                "uncertain": False,
                "error_code": "cancelled" if cancel_event.is_set() else "worker_exception",
                "error": f"{type(exc).__name__}: {exc}"[:300],
            },
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
