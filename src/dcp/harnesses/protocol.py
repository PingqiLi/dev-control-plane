"""Local harness contracts for session identity, hook notices and observable delivery."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

CAP_HOOK_ONLY = "hook_only"
CAP_EXTERNAL_QUEUE = "external_queue"
CAP_OBSERVED_WAKE = "observed_wake"

WakeOutcome = Literal[
    "wake_enqueued",
    "turn_started",
    "start_unconfirmed",
    "uncertain",
    "failed",
    "hook_only",
    "suppressed",
]
_SAFE_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
_MESSAGE_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,255}")


@dataclass(frozen=True)
class MessageWakeRef:
    """Delivery address and envelope metadata. Only validated IDs enter host prompts."""

    project_id: str
    message_id: str
    target_task_id: str | None
    target_harness: str
    target_owner_thread: str
    target_owner_gen: int = 0
    from_task_id: str | None = None
    from_harness: str | None = None
    kind: str = ""
    subject: str = ""
    from_model: str | None = None
    target_model: str | None = None
    target_host_id: str | None = None


@dataclass(frozen=True)
class WakeAttemptResult:
    """One delivery attempt. An uncertain side effect requires explicit reconciliation."""

    outcome: WakeOutcome
    detail: str
    external_ref: str | None = None
    capability: str = CAP_HOOK_ONLY
    retryable: bool = True


def valid_session_address(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    # Ordinary IDs are a strict subset of the address policy. Load Core only for extended targets.
    if _SAFE_ID.fullmatch(value):
        return True
    if ":" not in value and not value.startswith("%"):
        return False
    from ..core.harness_policy import SESSION_ADDRESS
    return bool(SESSION_ADDRESS.fullmatch(value))


def format_fixed_wake_prompt(ref: MessageWakeRef) -> str:
    notice = try_format_fixed_wake_prompt(ref)
    if notice is None:
        from ..core.errors import ValidationError
        raise ValidationError("Invalid coordination reference identifier")
    return notice


def try_format_fixed_wake_prompt(ref: MessageWakeRef) -> str | None:
    """Skip invalid mailbox references without loading the application error hierarchy."""
    for value, pattern in (
        (ref.project_id, _SAFE_ID),
        (ref.message_id, _MESSAGE_ID),
    ):
        if not isinstance(value, str) or not pattern.fullmatch(value):
            return None
    if ref.target_task_id is not None:
        if not isinstance(ref.target_task_id, str) or not _SAFE_ID.fullmatch(ref.target_task_id):
            return None
        target_label = ref.target_task_id
    else:
        if not valid_session_address(ref.target_owner_thread):
            return None
        target_label = f"session {ref.target_owner_thread}"
    return (
        f"DCP coordination notice for {target_label}. Read the message with:\n"
        f"dcp msg read --project {ref.project_id} --id {ref.message_id} --ack"
    )



@runtime_checkable
class IdentityCapability(Protocol):
    session_env: str
    require_session: bool

    def resolve_session_from_env(self, env: Mapping[str, str]) -> str | None: ...
    def resolve_session_from_hook(self, payload: Mapping[str, Any]) -> str | None: ...


@runtime_checkable
class HookCapability(Protocol):
    flat: bool
    requires_trust: bool
    path: Path
    coord_events: tuple[str, ...]

    def format_hook_output(self, event_name: str, notice_text: str, *, payload=None) -> dict: ...
    def format_guard(self, event_name: str, message: str | None) -> dict: ...
    def configure(self, path: Path, commands: Mapping[str, str], **options) -> dict: ...
    def inspect(self, path: Path, actions: tuple[str, ...], **options) -> dict: ...


@runtime_checkable
class WakeCapability(Protocol):
    capability: str

    def deliver_wake(self, target_thread: str, ref: MessageWakeRef, *, timeout_seconds: float = 15,
                     allow_headless_resume: bool = False) -> WakeAttemptResult: ...
    def observe_turn_started(self, target_thread: str, *, after_ts: float, msg_id: str) -> bool: ...
    def owns_local_session(self, target_thread: str) -> bool: ...
    def diagnose(self) -> dict: ...


@runtime_checkable
class HeadlessRunCapability(Protocol):
    def run(self, *, mode: Literal["readonly", "workspace_write", "workspace_dev", "workspace_full"] = "readonly",
            permission: str | None = None, clamp_permission: bool = False, prompt: str, workdir: Path,
            json_schema: dict | None = None, timeout_sec: float | None = None, **options) -> dict: ...


@runtime_checkable
class AgentHarness(Protocol):
    name: str
    identity: IdentityCapability
    hooks: HookCapability
    wake: WakeCapability
    headless_run: HeadlessRunCapability


@dataclass(frozen=True)
class Harness:
    name: str
    identity: IdentityCapability
    hooks: HookCapability
    wake: WakeCapability
    headless_run: HeadlessRunCapability
    family: str = ""
    aliases: tuple[str, ...] = ()

    def diagnose(self) -> dict:
        """Check the headless CLI and local authentication without running a turn."""
        from .health import diagnose

        return diagnose(self)
