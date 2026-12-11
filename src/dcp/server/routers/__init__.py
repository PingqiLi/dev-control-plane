"""Domain router mixins composed into `ControlPlaneApp`."""

from __future__ import annotations

from .acceptance import AcceptanceRouterMixin
from .base import HttpResponse, Route
from .compound import CompoundRouterMixin
from .coordination import CoordinationRouterMixin
from .deliver import DeliverRouterMixin
from .patrol import PatrolRouterMixin
from .tasks import TasksRouterMixin
from .ui import UiRouterMixin

__all__ = [
    "AcceptanceRouterMixin",
    "CompoundRouterMixin",
    "CoordinationRouterMixin",
    "DeliverRouterMixin",
    "HttpResponse",
    "PatrolRouterMixin",
    "Route",
    "TasksRouterMixin",
    "UiRouterMixin",
]
