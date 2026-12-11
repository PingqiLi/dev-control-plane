"""Scoped API authentication and GitHub webhook HMAC verification.

Secrets are referenced by environment variable name, never embedded in configs
or logged. Comparisons use constant-time digests.
"""

from __future__ import annotations

import hashlib
import hmac
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .errors import AuthenticationError, AuthorizationError, ValidationError
from .schema import check_env_name, check_slug, require

SCOPES = frozenset(
    {
        "projects:read",
        "projects:write",
        "events:read",
        "events:write",
        "operations:read",
        "operations:write",
        "operations:resolve",
        "verify:run",
        "verify:read",
        "deliver:submit",
        "deliver:skip_ci",
        "facts:read",
        "wake:read",
        "wake:ack",
        "notify:relay",
        "acceptance:review",
        "runner:execute",
        "tasks:read",
        "tasks:write",
    }
)


@dataclass(frozen=True)
class Principal:
    name: str
    projects: frozenset[str]
    scopes: frozenset[str]

    def require(self, scope: str, project_id: str | None = None) -> None:
        if scope not in self.scopes:
            raise AuthorizationError(f"missing scope '{scope}'")
        if project_id is None:
            if "*" not in self.projects:
                raise AuthorizationError("all-project scope required")
        elif "*" not in self.projects and project_id not in self.projects:
            raise AuthorizationError(f"not authorized for project '{project_id}'")


class Authenticator:
    def __init__(self, entries: tuple[tuple[bytes, Principal], ...]) -> None:
        require(len(entries) > 0, "at least one API principal is required")
        self._entries = entries

    @classmethod
    def from_dict(
        cls, config: dict[str, Any], *, environ: Mapping[str, str] | None = None
    ) -> Authenticator:
        env = os.environ if environ is None else environ
        rows = config.get("principals")
        require(isinstance(rows, list) and 1 <= len(rows) <= 64, "principals must have 1..64 rows")
        entries: list[tuple[bytes, Principal]] = []
        seen_names: set[str] = set()
        seen_digests: set[bytes] = set()
        for row in rows:
            require(isinstance(row, dict), "principal entry must be an object")
            name = check_slug(row.get("name"), "principal.name")
            require(name not in seen_names, f"duplicate principal name: {name}")
            seen_names.add(name)
            token_env = check_env_name(row.get("token_env"), "principal.token_env")
            secret = env.get(token_env, "")
            require(len(secret) >= 16, f"env var '{token_env}' missing or token too short (<16)")
            digest = hashlib.sha256(secret.encode("utf-8")).digest()
            require(digest not in seen_digests, "principals must not share tokens")
            seen_digests.add(digest)

            projects = row.get("projects", [])
            scopes = row.get("scopes", [])
            require(isinstance(projects, list) and len(projects) >= 1, "projects must be non-empty")
            require(isinstance(scopes, list) and len(scopes) >= 1, "scopes must be non-empty")
            for p in projects:
                if p != "*":
                    check_slug(p, "principal.project")
            for s in scopes:
                require(s in SCOPES, f"unknown scope: {s}")
            entries.append((digest, Principal(name, frozenset(projects), frozenset(scopes))))
        return cls(tuple(entries))

    def authenticate_header(self, authorization: str | None) -> Principal:
        if not authorization or not authorization.startswith("Bearer "):
            raise AuthenticationError("missing Bearer authorization header")
        token = authorization[7:]
        if not token:
            raise AuthenticationError("empty Bearer token")
        candidate = hashlib.sha256(token.encode("utf-8")).digest()
        matched: Principal | None = None
        for digest, principal in self._entries:
            if hmac.compare_digest(digest, candidate):
                matched = principal
        if matched is None:
            raise AuthenticationError("invalid Bearer token")
        return matched


def verify_github_hmac(raw_body: bytes, signature_header: str | None, secret: str) -> None:
    """Verify GitHub X-Hub-Signature-256 over exact raw HTTP request bytes."""
    if not secret:
        raise ValidationError("webhook secret is not configured")
    if not signature_header or not signature_header.startswith("sha256="):
        raise AuthenticationError("missing or malformed X-Hub-Signature-256 header")
    expected = "sha256=" + hmac.new(
        secret.encode("utf-8"), raw_body, hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected, signature_header):
        raise AuthenticationError("invalid webhook HMAC signature")
