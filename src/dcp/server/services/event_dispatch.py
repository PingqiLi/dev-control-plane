from __future__ import annotations

from typing import Any

from dcp.core import AuthorizationError, ValidationError


EVENT_DISPATCH_AUTH_KEY = "_dcp_dispatch_authority"


EVENT_DISPATCH_PROTECTED_KINDS: frozenset[str] = frozenset({"deliver"})


EVENT_DISPATCH_SCOPE_BY_KIND: dict[str, str] = {
    "verify": "verify:run",
    "observe_pr": "operations:write",
    "flush_wakes": "wake:ack",
}


WEBHOOK_EVENT_DISPATCH_KINDS: frozenset[str] = frozenset({"observe_pr"})


def resolve_event_dispatch_scope(op_kind: Any) -> tuple[str, str]:
    """Validate an event `dispatch_operation` kind and return `(normalized_kind, required_scope)`."""
    if not isinstance(op_kind, str) or not op_kind.strip():
        raise ValidationError("dispatch_operation must be a non-empty string")
    kind = op_kind.strip()
    if kind in EVENT_DISPATCH_PROTECTED_KINDS:
        raise AuthorizationError(
            f"operation kind '{kind}' cannot be dispatched via events; use dedicated /deliver or /land endpoint"
        )
    scope = EVENT_DISPATCH_SCOPE_BY_KIND.get(kind)
    if scope is None:
        raise ValidationError(f"unsupported event dispatch_operation kind: {kind}")
    return kind, scope
