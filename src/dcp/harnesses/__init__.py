"""Capability-based agent execution, identity, hook integration and wake delivery."""

from .identity import AgentIdentity
from .protocol import AgentHarness, HeadlessRunCapability, HookCapability, IdentityCapability, WakeCapability
from .registry import HarnessRegistry, default_harness_registry
