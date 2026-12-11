"""A routable agent endpoint and its declared execution capabilities."""

from dataclasses import dataclass


@dataclass(frozen=True)
class AgentIdentity:
    harness: str
    model: str = ""
    family: str = ""
    session_id: str = ""
    host_id: str = ""
    capabilities: tuple[str, ...] = ()
