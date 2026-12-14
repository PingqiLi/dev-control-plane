"""Capability-based agent execution, identity, hook integration and wake delivery."""

from .identity import AgentIdentity
from .protocol import AgentHarness, HeadlessRunCapability, HookCapability, IdentityCapability, WakeCapability


def __getattr__(name):
    if name in ("HarnessRegistry", "default_harness_registry"):
        from .registry import HarnessRegistry, default_harness_registry
        return {"HarnessRegistry": HarnessRegistry, "default_harness_registry": default_harness_registry}[name]
    if name in (
        "AgentPermissionGrant",
        "CallerContext",
        "ResolvedTarget",
        "detect_caller_context",
        "resolve_agent_permission",
        "resolve_agent_target",
    ):
        from .caller import (
            AgentPermissionGrant,
            CallerContext,
            ResolvedTarget,
            detect_caller_context,
            resolve_agent_permission,
            resolve_agent_target,
        )
        return {
            "AgentPermissionGrant": AgentPermissionGrant,
            "CallerContext": CallerContext,
            "ResolvedTarget": ResolvedTarget,
            "detect_caller_context": detect_caller_context,
            "resolve_agent_permission": resolve_agent_permission,
            "resolve_agent_target": resolve_agent_target,
        }[name]
    raise AttributeError(name)
