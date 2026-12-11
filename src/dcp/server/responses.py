"""Shared HTTP response and route types for ControlPlaneApp domain routers."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from functools import wraps

from ..core.errors import DetailedConflictError
from .ui import UI_SECURITY_HEADERS
from .ui.static import PublicAsset


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: dict[str, Any] = field(default_factory=dict)
    content_type: str = "application/json; charset=utf-8"
    raw_bytes: bytes | None = None
    headers: dict[str, str] = field(default_factory=dict)

    @classmethod
    def html(cls, status: int, markup: str, *, extra_headers: dict[str, str] | None = None) -> HttpResponse:
        hdrs = dict(UI_SECURITY_HEADERS)
        if extra_headers:
            hdrs.update(extra_headers)
        return cls(
            status=status,
            body={},
            content_type="text/html; charset=utf-8",
            raw_bytes=markup.encode("utf-8"),
            headers=hdrs,
        )

    @classmethod
    def public_asset(cls, asset: PublicAsset, version: str | None, if_none_match: str) -> HttpResponse:
        if version is not None and version != asset.version:
            return cls(404, {"error": "asset_version_not_found"}, headers={"Cache-Control": "no-store"})
        cache = "public, max-age=31536000, immutable" if version else "no-store"
        etag = f'"{asset.version}"'
        headers = {"ETag": "W/" + etag, "Vary": "Accept-Encoding", "Cache-Control": cache,
                   "X-Content-Type-Options": "nosniff"}
        matches = {tag.strip().removeprefix("W/") for tag in if_none_match.split(",")}
        unchanged = etag in matches or "*" in matches
        return cls(304 if unchanged else 200, content_type=asset.content_type,
                   raw_bytes=b"" if unchanged else asset.data, headers=headers)

    @classmethod
    def asset(cls, content_type: str, text: str) -> HttpResponse:
        return cls(
            status=200,
            body={},
            content_type=content_type,
            raw_bytes=text.encode("utf-8"),
            headers={"X-Content-Type-Options": "nosniff"},
        )


@dataclass(frozen=True)
class Route:
    method: str
    pattern: re.Pattern[str]
    handler: Callable[..., HttpResponse]

    def __post_init__(self):
        endpoint = self.handler

        @wraps(endpoint)
        def handle(*args, **kwargs):
            try:
                return endpoint(*args, **kwargs)
            except DetailedConflictError as exc:
                return HttpResponse(exc.http_status, {"error": exc.code, "message": str(exc), "detail": exc.detail})

        object.__setattr__(self, "handler", handle)
