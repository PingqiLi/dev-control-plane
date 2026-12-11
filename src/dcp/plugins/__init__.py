"""Plugin registry with pure generic core + dynamic `importlib.metadata.entry_points` discovery."""

from __future__ import annotations

from importlib import metadata
from ..core.errors import ValidationError

from .alembic_migration import AlembicMergePolicy
from .generic import (
    DeclarativeMergePolicy,
    DeclarativeReviewGate,
    DeclarativeVerifyProvider,
    FileInboxWakeNotifier,
    build_generic_plugin,
)
from .protocol import (
    AcceptanceVerifier,
    MergePolicy,
    PluginRegistry,
    ProjectPlugin,
    ReviewGate,
    VerifyProvider,
    WakeNotifier,
)
from .python_monorepo import PythonMonorepoPreset, PythonMonorepoVerifyProvider
from .strict_review import StrictSingleGenReviewGate

def default_registry(*, load_entry_points: bool = True) -> PluginRegistry:
    registry = PluginRegistry()
    registry.register(build_generic_plugin())
    if not load_entry_points:
        return registry

    for ep in metadata.entry_points(group="dcp.plugins"):
        try:
            plugin = ep.load()()
        except (ImportError, AttributeError) as exc:
            raise ValidationError(f"cannot load project plugin {ep.name!r}: {exc}") from exc
        if not isinstance(plugin, ProjectPlugin):
            raise ValidationError(f"invalid project plugin registered as {ep.name!r}")
        registry.register(plugin)
    return registry


__all__ = [
    "AcceptanceVerifier",
    "AlembicMergePolicy",
    "DeclarativeMergePolicy",
    "DeclarativeReviewGate",
    "DeclarativeVerifyProvider",
    "FileInboxWakeNotifier",
    "MergePolicy",
    "PluginRegistry",
    "ProjectPlugin",
    "PythonMonorepoPreset",
    "PythonMonorepoVerifyProvider",
    "ReviewGate",
    "StrictSingleGenReviewGate",
    "VerifyProvider",
    "WakeNotifier",
    "build_generic_plugin",
    "default_registry",
]
