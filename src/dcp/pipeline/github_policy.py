"""Project policy for optional GitHub synchronization."""

import math
from typing import Any

from ..core.errors import ValidationError

from ..core.projects import ProjectSpec


def resolve_github_sync_policy(spec: ProjectSpec) -> dict[str, Any]:
    """Single source of truth for GitHub sync enablement & background auto-pull policy.

    Shared by `dcp guide` and `WorkerPool._maybe_trigger_github_sync`:
    - `enabled`: True iff `provider == "github"` and `github_sync.enabled` is not explicitly False.
    - `task_authority`: normalized project task authority (defaults to `"dcp"` Local-First).
    - `auto_pull`: False when `not enabled` or `auto_sync is False`; when `task_authority == "dcp"`,
      defaults to False unless `auto_sync is True` is explicitly configured.
    """
    cfg = spec.config if isinstance(spec.config, dict) else {}
    task_authority = str(cfg.get("task_authority") or "dcp").strip() or "dcp"
    gh_cfg = cfg.get("github_sync") if isinstance(cfg.get("github_sync"), dict) else {}

    is_github = spec.provider == "github"
    enabled = bool(is_github and gh_cfg.get("enabled", True) is not False)

    auto_flag = gh_cfg.get("auto_sync")
    if not enabled or auto_flag is False:
        auto_pull = False
    elif task_authority == "dcp":
        auto_pull = auto_flag is True
    else:
        auto_pull = True

    explicit_interval = gh_cfg.get("poll_interval_seconds")
    try:
        poll_interval_seconds = float(explicit_interval) if explicit_interval is not None else 300.0
        min_rate_limit_remaining = int(gh_cfg.get("min_rate_limit_remaining", 200))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValidationError(f"invalid github_sync numeric configuration: {exc}") from exc
    if not math.isfinite(poll_interval_seconds):
        raise ValidationError("github_sync.poll_interval_seconds must be finite")
    if poll_interval_seconds <= 0:
        auto_pull = False

    auto_close_on_complete = bool(enabled and gh_cfg.get("auto_close_on_complete", False))

    return {
        "task_authority": task_authority,
        "enabled": enabled,
        "auto_pull": auto_pull,
        "explicit_auto_sync": auto_flag,
        "explicit_poll_interval": explicit_interval,
        "poll_interval_seconds": poll_interval_seconds,
        "min_rate_limit_remaining": min_rate_limit_remaining,
        "auto_close_on_complete": auto_close_on_complete,
    }
