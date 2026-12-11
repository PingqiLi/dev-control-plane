"""DCP project-agnostic core primitives."""

from .auth import Authenticator, Principal, verify_github_hmac
from .cache import ImmutableCache
from .cas import CasRef, CasStats, ContentStore
from .coordination import CoordinationStore
from .db import DEFAULT_CAS_MAX_BYTES, StateDB
from .engine import OperationEngine, OperationRecord
from .errors import (
    AuthenticationError,
    AuthorizationError,
    CapacityError,
    ConflictError,
    ControlPlaneError,
    NotFoundError,
    StaleClaimError,
    UnavailableError,
    ValidationError,
)
from .inbox import EventInbox, EventRecord
from .projects import ProjectRegistry, ProjectSpec, RegisteredProject
from .releases import ReleaseManager, ReleaseSlot
from .resources import ResourceConflictError, ResourceCoordinator, validate_resources_config
from .schedules import ScheduleRecord, ScheduleStore
from .tasks import (
    GITHUB_SYNCED_TASK_FIELDS,
    HARNESS_OPTIONS,
    SERVER_RESERVED_CONTEXT_KEYS,
    TaskBoard,
    TaskRecord,
    TaskSpec,
    normalize_task_labels,
    normalize_task_text,
    paths_overlap,
    sanitize_public_task_context,
)

__all__ = [
    "AuthenticationError",
    "Authenticator",
    "AuthorizationError",
    "CapacityError",
    "CasRef",
    "CasStats",
    "ConflictError",
    "ContentStore",
    "ControlPlaneError",
    "CoordinationStore",
    "DEFAULT_CAS_MAX_BYTES",
    "EventInbox",
    "EventRecord",
    "GITHUB_SYNCED_TASK_FIELDS",
    "HARNESS_OPTIONS",
    "ImmutableCache",
    "NotFoundError",
    "OperationEngine",
    "OperationRecord",
    "Principal",
    "ProjectRegistry",
    "ProjectSpec",
    "RegisteredProject",
    "ReleaseManager",
    "ReleaseSlot",
    "ResourceConflictError",
    "ResourceCoordinator",
    "SERVER_RESERVED_CONTEXT_KEYS",
    "ScheduleRecord",
    "ScheduleStore",
    "StaleClaimError",
    "StateDB",
    "TaskBoard",
    "TaskRecord",
    "TaskSpec",
    "UnavailableError",
    "ValidationError",
    "normalize_task_labels",
    "normalize_task_text",
    "paths_overlap",
    "sanitize_public_task_context",
    "validate_resources_config",
    "verify_github_hmac",
]
