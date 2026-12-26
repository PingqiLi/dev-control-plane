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
from .runs import finalize_run, read_meta, read_receipt, update_meta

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
    if meta is None:
        raise ValidationError(f"incomplete run directory: {run_dir}")
    if meta.get("state") == "cancelled" or (cancel_event is not None and cancel_event.is_set()):
        existing = read_receipt(run_dir)
        if existing is not None:
            return existing
        return finalize_run(
            run_dir,
            {
                "ok": False,
                "state": "cancelled",
                "cancelled": True,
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
                "error_code": "cancelled",
                "error": "cancelled before launch",
            },
        )
    req_path = run_dir / "request.json"
    if not req_path.is_file():
        raise ValidationError(f"incomplete run directory: {run_dir}")
    req = json.loads(req_path.read_text(encoding="utf-8"))
    registry = HarnessRegistry()
    orig_harness = meta["harness"]
    host = registry.resolve(orig_harness)
    workdir = Path(meta["workdir"])
    perm = meta.get("permission") or {}
    effective = perm.get("effective", "workspace_dev")
    ceiling = perm.get("ceiling", effective)
    orig_session_id = req.get("resume_session_id") or ""
    ephemeral = bool(req.get("ephemeral", False))
    wall_timeout = req.get("timeout_sec")
    idle_timeout = req.get("idle_timeout_sec")
    transport = req.get("transport") or "auto"
    max_tool_calls = req.get("max_tool_calls")
    max_tokens = req.get("max_tokens")
    max_turns = req.get("max_turns")
    max_budget_usd = req.get("max_budget_usd")

    def _on_progress(update: dict[str, Any]) -> None:
        update_meta(run_dir, update)

    def _invoke(target_host, target_model: str | None, target_effort: str, target_ceiling: str, session_id: str):
        return target_host.headless_run.run(
            permission=effective,
            clamp_permission=bool(req.get("clamp_permission")),
            prompt=req["prompt"],
            workdir=workdir,
            model=target_model or None,
            effort=target_effort,
            session_id=session_id,
            force_sandbox=bool(meta.get("sandbox")),
            timeout_sec=wall_timeout,
            idle_timeout_sec=idle_timeout,
            json_schema=req.get("json_schema"),
            ceiling_override=target_ceiling,
            disable_dcp_config=True,
            extra_env=req.get("extra_env"),
            cancel_event=cancel_event,
            persist_session=not ephemeral,
            stream_events=True,
            artifacts_dir=run_dir,
            on_progress=_on_progress,
            transport=transport,
            max_tool_calls=max_tool_calls,
            max_tokens=max_tokens,
            max_turns=max_turns,
            max_budget_usd=max_budget_usd,
        )

    raw = _invoke(host, meta.get("model"), meta.get("effort", ""), ceiling, orig_session_id)
    chosen_harness = orig_harness
    chosen_model = meta.get("model", "")
    chosen_effort = meta.get("effort", "")
    chosen_source = meta.get("target_source", "explicit")
    fallback_from: str | None = None

    if req.get("allow_fallback") and req.get("fallbacks") and _can_fallback(raw):
        for fb_spec in req["fallbacks"]:
            if cancel_event is not None and cancel_event.is_set():
                break
            try:
                fb_target = resolve_agent_target(registry, target=fb_spec)
                if not fb_target.effort and chosen_effort:
                    fb_target = resolve_agent_target(registry, target=fb_spec, effort=chosen_effort)
                fb_ceiling = ceiling
                if fb_target.explicit_ceiling and PERMISSION_LEVELS[fb_target.explicit_ceiling] < PERMISSION_LEVELS[fb_ceiling]:
                    fb_ceiling = fb_target.explicit_ceiling
                fb_host = registry.resolve(fb_target.harness)
                fb_session_id = orig_session_id if fb_target.harness == orig_harness else ""
                fb_raw = _invoke(fb_host, fb_target.model, fb_target.effort, fb_ceiling, fb_session_id)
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

    was_cancelled = bool(raw.get("cancelled")) or (cancel_event is not None and cancel_event.is_set())
    latest_meta = read_meta(run_dir) or meta
    session_id = raw.get("session_id") or latest_meta.get("session_id")
    resumable = bool(session_id) and not ephemeral
    error_code = "cancelled" if was_cancelled else raw.get("error_code")
    receipt: dict[str, Any] = {
        "ok": False if was_cancelled else bool(raw.get("ok")),
        "cancelled": was_cancelled,
        "harness": chosen_harness,
        "model": chosen_model,
        "effort": chosen_effort,
        "target_source": chosen_source,
        "profile": meta.get("profile"),
        "workdir": str(workdir),
        "sandbox": bool(meta.get("sandbox")),
        "depth": meta.get("depth", 1),
        "permission": perm,
        "session_id": session_id,
        "transport": raw.get("transport") or latest_meta.get("transport"),
        "capabilities": raw.get("capabilities") or latest_meta.get("capabilities"),
        "resumable": resumable,
        "timeout_kind": None if was_cancelled else raw.get("timeout_kind"),
        "progress": raw.get("progress") or latest_meta.get("progress"),
        "partial_response_preview": None if (not was_cancelled and raw.get("ok")) else raw.get("partial_response_preview"),
        "response": "" if (was_cancelled or error_code in ("idle_timeout", "wall_timeout", "budget_exceeded")) else raw.get("response", ""),
        "structured_output": None if was_cancelled else raw.get("structured_output"),
        "denied_actions": raw.get("denied_actions") or [],
        "usage": raw.get("usage"),
        "elapsed_s": raw.get("elapsed_s", round(time.monotonic() - started, 2)),
        "exit_code": None if was_cancelled else raw.get("returncode"),
        "uncertain": False if was_cancelled else bool(raw.get("uncertain")),
        "error_code": error_code,
        "error": "cancelled" if was_cancelled else raw.get("error"),
    }
    if error_code == "budget_exceeded" and raw.get("budget_detected_at"):
        receipt["budget_detected_at"] = raw["budget_detected_at"]
    if raw.get("transport_fallback_reason"):
        receipt["transport_fallback_reason"] = raw["transport_fallback_reason"]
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
