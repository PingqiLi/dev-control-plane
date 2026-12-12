"""Read one bounded declaration from the same repository snapshot as the cards."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from functools import lru_cache
import os
from pathlib import Path
import stat
from typing import TYPE_CHECKING

from dcp.core.domain_map import DomainMap, FILENAME, MAX_BYTES

if TYPE_CHECKING:
    from .compound.cards import CompoundCard


@lru_cache(maxsize=32)
def _from_tree(repo: Path, tree: str, git: Callable[..., str]) -> DomainMap | None:
    entry = git(repo, "ls-tree", "-l", tree, "--", FILENAME).strip()
    if not entry:
        return None
    mode, kind, blob, size, _ = entry.split()
    if mode not in ("100644", "100755") or kind != "blob" or int(size) > MAX_BYTES:
        raise ValueError(f"{FILENAME} must be a bounded regular file")
    return DomainMap.parse(git(repo, "cat-file", "blob", blob).encode())


def read_domain_map(repo: Path, tree: str | None, git: Callable[..., str]) -> DomainMap | None:
    if tree:
        return _from_tree(repo, tree, git)
    path = repo / FILENAME
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise ValueError(f"{FILENAME} must be a regular file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError(f"{FILENAME} must be a regular file")
        return DomainMap.parse(handle.read(MAX_BYTES + 1))


def attribute_card(card: CompoundCard, mapping: DomainMap) -> CompoundCard:
    declared = set(card.related_domains)
    if card.domain:
        declared.add(card.domain)
    if unknown := declared - mapping.ids:
        raise ValueError("unknown domain: " + ", ".join(sorted(unknown)))
    anchors = [a.partition(":")[0] for a in card.code_anchors]
    by_anchor = {m[0] for p in anchors if (m := mapping.lookup(p))}
    by_scope = {m[0] for p in card.applies_to_paths if (m := mapping.lookup(p))}
    candidates = by_anchor or by_scope
    primary = card.domain
    basis = "declared" if primary else "unmapped"
    if not primary and len(candidates) == 1:
        primary = next(iter(candidates))
        basis = "code_anchors" if by_anchor else "applies_to_paths"
    elif not primary and candidates:
        basis = "ambiguous"
    related = (declared | by_anchor | by_scope) - {primary}
    return replace(card, domain=primary, related_domains=tuple(sorted(related)), domain_basis=basis)
