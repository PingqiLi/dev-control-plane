"""Loopback trusted reverse proxy authorization and optional portal navigation."""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..core.errors import AuthorizationError, ValidationError
from ..core.schema import load_config_file

def is_loopback_host(host: str) -> bool:
    """Return True iff `host` is a strict loopback bind/peer address (fail-closed)."""
    cleaned = str(host or "").strip().lower()
    if not cleaned:
        return False
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if cleaned in ("localhost", "localhost."):
        return True
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped.is_loopback
    return False


def _normalize_origin(url: str) -> tuple[str, str]:
    parsed = urlsplit(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValidationError(f"invalid origin URL: {url}")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValidationError(f"origin URL must not contain credentials/query/fragment: {url}")
    if parsed.path not in ("", "/"):
        raise ValidationError(f"origin URL must not contain a path: {url}")
    origin = f"{parsed.scheme}://{parsed.netloc}".lower()
    return origin, parsed.netloc.lower()


def _validate_portal_url(url: str) -> str:
    parsed = urlsplit(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValidationError(f"invalid portal URL: {url}")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValidationError(f"portal URL must not embed credentials, query, or fragment: {url}")
    return url.strip()


@dataclass(frozen=True)
class TrustedProxyConfig:
    """Configuration for Trusted proxy access boundary and fixed home navigation."""

    enabled: bool = False
    app_id: str = "local.dcp"
    portal_label: str = "Portal"
    identity_header: str = "X-Forwarded-User"
    portal_url: str | None = None
    allowed_origins: frozenset[str] = frozenset()
    allowed_hosts: frozenset[str] = frozenset()
    allowed_users: frozenset[str] = frozenset()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TrustedProxyConfig:
        unknown = set(data) - ({field.name for field in fields(cls)} | {"origin"})
        if unknown:
            raise ValidationError(f"unknown trusted proxy settings: {sorted(unknown)}")
        enabled = data.get("enabled", False)
        if not isinstance(enabled, bool):
            raise ValidationError("enabled must be a boolean")
        for key in ("allowed_origins", "allowed_hosts", "allowed_users"):
            if key in data and not (isinstance(data[key], list) and all(isinstance(v, str) for v in data[key])):
                raise ValidationError(f"{key} must be a list of strings")
        identity_header = data.get("identity_header", "X-Forwarded-User")
        if not isinstance(identity_header, str) or not re.fullmatch(r"[a-zA-Z0-9-]+", identity_header):
            raise ValidationError("identity_header must be an HTTP header name")
        app_id = str(data.get("app_id") or "local.dcp")
        raw_url = data.get("portal_url")
        portal_url = _validate_portal_url(str(raw_url)) if raw_url else None

        origins: set[str] = set()
        hosts: set[str] = set()
        raw_origins = list(data.get("allowed_origins") or [])
        if data.get("origin"):
            raw_origins.append(data["origin"])
        for o in raw_origins:
            norm_o, netloc = _normalize_origin(str(o))
            origins.add(norm_o)
            hosts.add(netloc)
        for h in data.get("allowed_hosts") or []:
            hosts.add(str(h).strip().lower())

        raw_users = data.get("allowed_users") or []
        users = frozenset(
            str(u).strip().lower()
            for u in raw_users
            if isinstance(u, str) and str(u).strip() and not str(u).strip().lower().startswith("tag:")
        )
        if enabled:
            if not origins or not hosts:
                raise ValidationError("Trusted proxy access requires at least one allowed origin/host")
            if not users:
                raise ValidationError("Trusted proxy access requires non-empty allowed_users allowlist")
        return cls(
            enabled=enabled,
            app_id=app_id,
            identity_header=identity_header,
            portal_label=str(data.get("portal_label") or "Portal"),
            portal_url=portal_url,
            allowed_origins=frozenset(origins),
            allowed_hosts=frozenset(hosts),
            allowed_users=users,
        )

    @classmethod
    def from_file(cls, path: Path) -> TrustedProxyConfig:
        data = load_config_file(path)
        data.setdefault("enabled", True)
        return cls.from_dict(data)

    def validate_bind_host(self, host: str) -> None:
        """Enforce that trusted proxy mode binds strictly to loopback."""
        if self.enabled and not is_loopback_host(host):
            raise ValidationError(
                f"Trusted proxy access trusts reverse-proxy identity headers and must bind to a loopback host "
                f"(got '{host}')"
            )

    def check_request(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        *,
        client_host: str | None = None,
        has_bearer_auth: bool = True,
    ) -> str | None:
        """Validate trusted proxy headers. Returns authenticated user login or None."""
        if not self.enabled:
            return None

        peer_is_loopback = client_host is not None and is_loopback_host(client_host)

        # Only loopback /health (GET/HEAD) is exempt from proxy identity enforcement
        if path == "/health" and method in ("GET", "HEAD") and peer_is_loopback:
            return None

        # GitHub webhooks are authenticated by per-project HMAC-SHA256 signatures.
        if method == "POST" and re.fullmatch(r"/v1/projects/[^/]+/webhooks/github", path):
            return None

        host_hdr = (headers.get("host") or "").strip().lower()
        # Allow loopback CLI / Pull Runner Bearer API calls on /v1/ to pass through to
        # ControlPlaneApp's strict Bearer Authenticator (only when Bearer auth is actually enabled).
        if (
            has_bearer_auth
            and peer_is_loopback
            and re.fullmatch(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]+)?", host_hdr)
            and (headers.get("authorization") or "").startswith("Bearer ")
            and path.startswith("/v1/")
        ):
            return None

        if not peer_is_loopback:
            raise AuthorizationError(
                "forbidden: Trusted proxy access only accepts reverse-proxy identity headers from loopback peers"
            )

        if not host_hdr or host_hdr not in self.allowed_hosts:
            raise AuthorizationError("forbidden: host header does not match allowed trusted proxy origin")

        user_hdr = (headers.get(self.identity_header.lower()) or "").strip().lower()
        if not user_hdr or user_hdr.startswith("tag:") or user_hdr not in self.allowed_users:
            raise AuthorizationError("forbidden: valid allowlisted proxy identity is required")

        if method not in ("GET", "HEAD", "OPTIONS"):
            origin_hdr = (headers.get("origin") or "").strip().lower()
            if not origin_hdr or origin_hdr not in self.allowed_origins:
                raise AuthorizationError("forbidden: mutating request Origin does not match trusted proxy origin")

        return user_hdr
