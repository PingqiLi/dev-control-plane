"""Build advisory check references from card data. Never interpret prose as code."""
from __future__ import annotations

import hashlib
from pathlib import PurePosixPath
import re
from typing import Protocol


class CheckSource(Protocol):
    mechanism: str
    trigger: str | None
    expected: str | None


def check_ref(card: CheckSource) -> str:
    """Keep identity independent of card filenames, wording of the check and revisions."""
    normalized = " ".join(card.mechanism.casefold().split())
    return "risk-" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:20]


def safe_guard_path(text: str) -> bool:
    """Only allow a relative file reference, never flags, selectors or shell syntax."""
    path = text.removeprefix("./")
    return bool(re.fullmatch(r"[\w][\w./-]*", path)
                and not any(p in {"", ".", ".."} for p in path.split("/"))
                and PurePosixPath(path).suffix)


def author_check(card: CheckSource, version: str, matches: list[str], *, guard_verified: bool) -> dict:
    """A file reference is a place to check, never evidence of passing or test coverage."""
    fields = {"check_ref": check_ref(card), "card_version": version, "matched_paths": matches, "verification": "manual"}
    if card.trigger and card.expected:
        fields.update(trigger=card.trigger, expected=card.expected)
        if guard_verified:
            fields["verification"] = "test_reference"
    return fields
