"""Verify causal anchors against pinned Git objects without trusting a rendered prompt."""
from __future__ import annotations

import re
import subprocess
import tempfile
from pathlib import Path

from ..core.errors import ValidationError
from ..core.schema import check_safe_relpath


MAX_PATCH_BYTES = 2 * 1024 * 1024
_MAX_BLOB_BYTES = 512 * 1024
_MAX_LOCATIONS = 16
_ANCHOR = re.compile(r"(?<![\w./:-])(?P<old>old:)?(?P<path>[^\s:`]+):(?P<line>[1-9]\d{0,8})\b")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _delta_baseline_issue(workdir: Path, prior: str, head: str, base: str) -> str:
    if not prior or not head:
        return "missing prior review SHA or reviewed head"
    if any(re.fullmatch(r"[0-9a-fA-F]{4,64}", oid) is None for oid in (prior, head, base) if oid):
        return "invalid prior review SHA or reviewed head"
    try:
        for ancestor, descendant in ((prior, head), (base, prior)):
            if not ancestor:
                continue
            proc = subprocess.run(
                _git(workdir, "merge-base", "--is-ancestor", ancestor, descendant),
                capture_output=True, timeout=5, check=False,
            )
            if proc.returncode == 1:
                return "incomparable base: prior review and candidate are not on the same ancestry"
            if proc.returncode:
                return "unreachable prior review SHA or candidate base"
    except (OSError, subprocess.TimeoutExpired):
        return "could not verify ancestry of the prior review SHA"
    return ""


def _git(repo, *args):
    return ["git", "--no-replace-objects", "-C", str(repo), *args]


def _changed_intervals(repo, prior, head):
    args = _git(repo, "-c", "core.quotePath=false", "diff", "--no-ext-diff", "--no-textconv",
                "--no-color", "--unified=0", "--inter-hunk-context=0", "--find-renames=50%", "-l100",
                "--src-prefix=a/", "--dst-prefix=b/", prior, head, "--")
    with tempfile.TemporaryFile() as stream:
        subprocess.run(args, stdout=stream, stderr=subprocess.DEVNULL, timeout=5, check=True)
        stream.seek(0)
        patch = stream.read(MAX_PATCH_BYTES + 1)
    if len(patch) > MAX_PATCH_BYTES:
        raise ValueError("patch_budget")
    changes = {}
    old = new = None
    in_hunk = False
    for line in patch.decode("utf-8", errors="replace").split("\n"):
        if line.startswith("diff --git "):
            old = new = None
            in_hunk = False
        elif match := _HUNK.match(line):
            in_hunk = True
            a, n, b, m = (int(v) if v is not None else 1 for v in match.groups())
            for path, is_old, start, length in ((old, True, a, n), (new, False, b, m)):
                if path and length:
                    changes.setdefault((path, is_old), []).append(range(start, start + length))
        elif not in_hunk and line.startswith("--- a/"):
            old = line[6:].rstrip("\t")
        elif not in_hunk and line.startswith("+++ b/"):
            new = line[6:].rstrip("\t")
    return changes


def _read_lines(repo, oid, path):
    target = f"{oid}:{check_safe_relpath(path)}"
    size = subprocess.run(_git(repo, "cat-file", "-s", target), capture_output=True, timeout=2, check=True)
    if int(size.stdout) > _MAX_BLOB_BYTES:
        raise ValueError("blob_budget")
    result = subprocess.run(_git(repo, "cat-file", "blob", target), capture_output=True, timeout=2, check=True)
    if b"\0" in result.stdout:
        raise ValueError("binary_object")
    return [line.rstrip("\r") for line in result.stdout.decode("utf-8", errors="replace").split("\n")]


def _verify_one(finding, changes, lines):
    cause = str(finding.get("regression_cause") or "").strip()
    anchors = list(_ANCHOR.finditer(cause))
    if not anchors or not re.search(r"\w", _ANCHOR.sub("", cause)):
        return "insufficient", "missing_anchor"
    matched_delta = False
    valid_anchors = 0
    for anchor in anchors:
        try:
            path = check_safe_relpath(anchor["path"])
        except ValidationError:
            continue
        valid_anchors += 1
        if any(int(anchor["line"]) in span for span in changes.get((path, bool(anchor["old"])), ())):
            matched_delta = True
            break
    if not valid_anchors:
        raise ValidationError("no safe relative path anchor in regression_cause")
    if not matched_delta:
        return "unrelated", "not_in_delta"
    location = _ANCHOR.match(str(finding.get("location") or "").strip().strip("`"))
    quote = str(finding.get("evidence_quote") or finding.get("evidence") or "").replace("\r\n", "\n").strip()
    if not location or not quote:
        return "insufficient", "missing_trigger"
    source = lines(location["path"], bool(location["old"]))
    number = int(location["line"]) - 1
    excerpt = "\n".join(source[number:number + quote.count("\n") + 1])
    if not excerpt or quote not in excerpt:
        return "insufficient", "unverified_quote"
    return "verified", "changed_hunk"


def review_delta_evidence(repo, prior, head, base, findings):
    """Use a bounded, zero-context patch plus exact trigger lines from the pinned tree."""
    def missing(reason):
        return [{"status": "insufficient", "reason": reason} for _ in findings]

    if not repo or len(findings) > _MAX_LOCATIONS:
        return missing("missing_repository_or_over_budget")
    if any(not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", oid or "") for oid in (prior, head)):
        return missing("unpinned_commit")
    issue = _delta_baseline_issue(Path(repo), prior, head, base or "")
    if issue:
        return missing(issue)
    try:
        changes = _changed_intervals(repo, prior, head)
    except (OSError, subprocess.SubprocessError, ValueError):
        return missing("delta_unavailable")

    blobs = {}
    def lines(path, old):
        if (path, old) not in blobs:
            blobs[path, old] = _read_lines(repo, prior if old else head, path)
        return blobs[path, old]

    evidence = []
    for item in findings:
        try:
            status, reason = _verify_one(item, changes, lines)
        except (OSError, subprocess.SubprocessError, ValidationError, ValueError):
            status, reason = "insufficient", "unreadable_evidence"
        evidence.append({"status": status, "reason": reason})
    return evidence
