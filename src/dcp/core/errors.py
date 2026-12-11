"""Domain error hierarchy with stable machine-readable codes."""

from __future__ import annotations


class ControlPlaneError(Exception):
    """Base error for all control-plane failures."""

    code: str = "control_plane_error"
    http_status: int = 500


class ValidationError(ControlPlaneError):
    code = "validation_error"
    http_status = 400


class AuthenticationError(ControlPlaneError):
    code = "unauthenticated"
    http_status = 401


class AuthorizationError(ControlPlaneError):
    code = "forbidden"
    http_status = 403


class NotFoundError(ControlPlaneError):
    code = "not_found"
    http_status = 404


class ConflictError(ControlPlaneError):
    code = "conflict"
    http_status = 409


class DetailedConflictError(ConflictError):
    """A conflict whose resolution needs machine-readable information."""
    def __init__(self, message: str, detail: dict):
        super().__init__(message)
        self.detail = detail


class CapacityError(ControlPlaneError):
    code = "capacity_exceeded"
    http_status = 429


class StaleClaimError(ControlPlaneError):
    code = "stale_claim"
    http_status = 409


class UnavailableError(ControlPlaneError):
    code = "unavailable"
    http_status = 503

    def __init__(
        self,
        message: str = "",
        *,
        http_status_code: int | None = None,
        error_kind: str = "transient",
        retryable: bool = True,
    ) -> None:
        super().__init__(message)
        self.http_status_code = http_status_code
        self.error_kind = error_kind
        self.retryable = bool(retryable)
