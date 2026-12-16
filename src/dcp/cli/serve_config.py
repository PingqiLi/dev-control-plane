"""Helpers for loading and validating `dcp serve` runtime configuration."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..core.schema import load_config_file, loads_strict_json, require

WEBHOOK_SECRETS_ENV = "DCP_WEBHOOK_SECRETS_JSON"


def _validate_secrets_mapping(raw: Any, label: str, *, allow_projects_wrapper: bool) -> dict[str, str]:
    require(isinstance(raw, dict), f"{label} must be a JSON object mapping project_id to secret")
    if allow_projects_wrapper and "projects" in raw and isinstance(raw["projects"], dict):
        require(len(raw) == 1, f"{label} must not mix top-level secrets with a 'projects' table")
        source: Mapping[Any, Any] = raw["projects"]
        entry_prefix = f"{label}.projects"
    else:
        source = raw
        entry_prefix = label

    validated: dict[str, str] = {}
    for pid, secret in source.items():
        require(
            type(pid) is str and bool(pid.strip()) and pid == pid.strip(),
            f"{entry_prefix} project_id must be a non-empty string without surrounding whitespace",
        )
        require(
            not any(ord(ch) < 32 or ord(ch) == 127 for ch in pid),
            f"{entry_prefix} project_id contains control characters",
        )
        require(
            type(secret) is str and bool(secret.strip()),
            f"{entry_prefix}[{pid!r}] secret must be a non-empty string",
        )
        validated[pid] = secret
    return validated


def load_webhook_secrets(
    config_path: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Load and merge GitHub webhook secrets from env and optional JSON/TOML file.

    Precedence: `--webhook-secrets-config` overrides `DCP_WEBHOOK_SECRETS_JSON`
    for matching project IDs. Fails closed with `ValidationError` on malformed
    JSON/TOML, non-object roots, or empty/non-string secret values.
    """
    env_map = os.environ if env is None else env
    merged: dict[str, str] = {}

    raw_env = env_map.get(WEBHOOK_SECRETS_ENV)
    if raw_env is not None and raw_env.strip():
        parsed = loads_strict_json(raw_env)
        merged.update(_validate_secrets_mapping(parsed, WEBHOOK_SECRETS_ENV, allow_projects_wrapper=False))

    if config_path is not None:
        doc = load_config_file(Path(config_path).expanduser())
        merged.update(_validate_secrets_mapping(doc, "--webhook-secrets-config", allow_projects_wrapper=True))

    return merged
