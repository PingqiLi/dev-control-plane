"""Optional, deterministic development ownership. Never grants a path lease."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import hashlib
import re
import tomllib
from types import MappingProxyType

FILENAME = ".dcp-domains.toml"
MAX_BYTES = 256 * 1024


def domain_id(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", value):
        raise ValueError("invalid domain identifier")
    return value


def _path(value: str) -> str:
    if not isinstance(value, str) or value.strip() != value or re.search(r"[\x00-\x1f\x7f\\*?\[\]:]", value):
        raise ValueError("expected a literal repository-relative path")
    value = value.removeprefix("./").removesuffix("/")
    if any(part in ("", ".", "..", ".git") for part in value.split("/")):
        raise ValueError("expected a literal repository-relative path")
    return value


@dataclass(frozen=True)
class DomainMap:
    rules: Mapping[str, str]
    ids: frozenset[str]
    digest: str

    @classmethod
    def parse(cls, data: bytes) -> DomainMap:
        if len(data) > MAX_BYTES:
            raise ValueError(f"{FILENAME} exceeds {MAX_BYTES} bytes")
        doc = tomllib.loads(data.decode("utf-8"))
        if set(doc) != {"version", "domains"} or type(doc["version"]) is not int or doc["version"] != 1:
            raise ValueError(f"{FILENAME} requires version = 1 and domains")
        domains = doc["domains"]
        if not isinstance(domains, dict) or not 1 <= len(domains) <= 128:
            raise ValueError("expected 1 to 128 domains")
        rules = {}
        for name, entry in domains.items():
            domain_id(name)
            if not isinstance(entry, dict) or set(entry) != {"paths"} or not isinstance(entry["paths"], list):
                raise ValueError(f"domains.{name} requires a paths array")
            for raw in entry["paths"]:
                path = _path(raw)
                if path in rules:
                    raise ValueError(f"duplicate domain rule for {path}")
                rules[path] = name
        return cls(MappingProxyType(rules), frozenset(domains), hashlib.sha256(data).hexdigest())

    def lookup(self, path: str) -> tuple[str, str] | None:
        try:
            rule = _path(path)
        except ValueError:
            return None
        while rule:
            if rule in self.rules:
                return self.rules[rule], rule
            rule = rule.rpartition("/")[0]
        return None

    def explain(self, paths: Iterable[str], *, limit: int = 16) -> dict:
        matches, domains = [], set()
        unique = sorted(set(paths))
        for path in unique:
            name, rule = self.lookup(path) or (None, None)
            if name:
                domains.add(name)
            if len(matches) < limit:
                matches.append({"path": path, "domain": name, "rule": rule})
        return {"sha256": self.digest, "domains": sorted(domains), "matches": matches,
                "omitted": len(unique) - len(matches)}
