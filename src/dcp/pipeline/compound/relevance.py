"""Rank local evidence without equating domain membership with a match."""
from __future__ import annotations

from pathlib import PurePosixPath

from dcp.core.domain_map import DomainMap


def _module_siblings(path: str, scope: str) -> bool:
    # A directory is a storage boundary. Require a whole module name in
    # common (e.g. jobs.py and jobs_queue.py), not merely a shared token.
    a, b = PurePosixPath(path), PurePosixPath(scope)
    if a.parent != b.parent or not a.suffix or not b.suffix:
        return False
    short, long = sorted((a.stem, b.stem), key=len)
    return short not in {"index", "__init__", "main"} and (
        short == long or long.startswith((short + "_", short + "-", short + "."))
    )


def relevance(card, owned: set[str], scopes: list[str], mapping: DomainMap):
    """Return the strongest evidence and the actual paths supporting it.

    An exact contract file remains relevant even if its owner is a peer.
    Domain disagreement suppresses inherited directory matches only.
    """
    anchors = {a.partition(":")[0].removeprefix("./") for a in card.code_anchors}
    domains = set(card.related_domains)
    if card.domain:
        domains.add(card.domain)
    hits = []
    for original in sorted(owned):
        path = original.rstrip("/")
        if path in anchors:
            hits.append((0, -len(path), original))
            continue
        rule = mapping.lookup(path)
        for raw in scopes:
            scope = raw.rstrip("/")
            if scope == path:
                hits.append((1, -len(scope), original))
                continue
            if domains and rule and rule[0] not in domains:
                continue
            if path.startswith(scope + "/") or scope.startswith(path + "/"):
                hits.append((2, -len(scope), original))
                continue
            # Siblings in an explicitly mapped subdirectory are discovery hints.
            # Never recommend all files at the domain root or in a shared gateway.
            if rule and rule[0] in domains and not raw.endswith("/") and mapping.lookup(scope) == rule:
                parent = PurePosixPath(path).parent
                if (_module_siblings(path, scope) and str(parent).startswith(rule[1] + "/")
                        and len(parent.parts) >= 2):
                    hits.append((3, -len(scope), original))
    if not hits:
        return None
    strength, length, _ = min(hits)
    return strength, length, frozenset(p for level, _, p in hits if level == strength)


MATCH_KINDS = ("anchor", "exact_path", "path_overlap", "same_module")
