"""Capability-based agent execution, identity, hook integration and wake delivery."""

from .identity import AgentIdentity
from .protocol import AgentHarness, HeadlessRunCapability, HookCapability, IdentityCapability, WakeCapability


def __getattr__(name):
    if name in ("HarnessRegistry", "default_harness_registry"):
        from .registry import HarnessRegistry, default_harness_registry
        return {"HarnessRegistry": HarnessRegistry, "default_harness_registry": default_harness_registry}[name]
    raise AttributeError(name)
