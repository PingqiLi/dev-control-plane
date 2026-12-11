"""Request attribution inherited by operations submitted within a dispatch."""
from contextvars import ContextVar

request_id: ContextVar[str | None] = ContextVar("dcp_request_id", default=None)
