"""Fail-closed pytest command rewriting for managed targeted reruns.

Rewrites only matching pytest verification lanes so they execute the exact requested
pytest node IDs. Refuses to fall back to a full suite if node IDs are missing/invalid,
no pytest lane matches, or a shell-wrapped command cannot be rewritten unambiguously.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import replace
from pathlib import Path
from typing import Iterable

from ..core.contracts import CheckCommand, RunSpec
from ..core.errors import ValidationError
from ..core.test_failures import is_synthetic_unknown_nodeid
from ..core.test_timings import normalize_lane_family

_SHELL_BINS = frozenset({"sh", "bash", "dash", "zsh"})
_PYTEST_VALUE_FLAGS = frozenset(
    {
        "-c",
        "-k",
        "-m",
        "-n",
        "-o",
        "-p",
        "-r",
        "-W",
        "--basetemp",
        "--confcutdir",
        "--cov",
        "--cov-config",
        "--cov-report",
        "--dist",
        "--durations",
        "--durations-min",
        "--ignore",
        "--ignore-glob",
        "--import-mode",
        "--junitxml",
        "--junit-prefix",
        "--log-cli-level",
        "--log-level",
        "--maxfail",
        "--numprocesses",
        "--override-ini",
        "--rootdir",
        "--tb",
        "--timeout",
        "--tx",
    }
)
_STRIP_VALUE_FLAGS = frozenset({"-k", "-m"})
_RESUME_UNSAFE_FLAGS = frozenset(
    {"--lf", "--last-failed", "--ff", "--failed-first", "--sw", "--stepwise", "--stepwise-skip", "--nf", "--new-first"}
)
_SHELL_KEYWORDS = frozenset({"if", "then", "elif", "else", "for", "while", "until", "case", "{", "!"})
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


def validate_targeted_nodeids(raw_nodeids: Iterable[str]) -> tuple[str, ...]:
    """Validate and deduplicate exact pytest node IDs (fail-closed on empty/unknown/unsafe)."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in raw_nodeids:
        if not isinstance(raw, str):
            raise ValidationError("targeted_nodeids must be strings")
        nid = raw.strip()
        if not nid:
            continue
        if is_synthetic_unknown_nodeid(nid):
            raise ValidationError(
                f"cannot target unknown failure marker {nid!r}; exact pytest nodeid is unavailable"
            )
        if _CONTROL_CHARS_RE.search(nid):
            raise ValidationError(f"invalid control character in pytest nodeid {nid!r}")
        if nid.startswith("-"):
            raise ValidationError(f"invalid pytest nodeid starting with '-': {nid!r}")
        file_part = nid.split("::", 1)[0]
        if ".." in Path(file_part).parts or file_part.startswith("/"):
            raise ValidationError(f"unsafe path in pytest nodeid {nid!r}")
        if "::" not in nid and not file_part.endswith(".py"):
            raise ValidationError(
                f"targeted nodeid {nid!r} must be an exact pytest nodeid (path::test) or .py test module"
            )
        if nid not in seen:
            seen.add(nid)
            out.append(nid)
    if not out:
        raise ValidationError("targeted rerun requires at least one exact pytest nodeid")
    return tuple(out)


def _find_pytest_token_end(tokens: tuple[str, ...] | list[str]) -> int | None:
    if not tokens:
        return None
    first_base = Path(tokens[0]).name.lower()
    if first_base == "pytest" or first_base == "py.test" or first_base.startswith("pytest-"):
        return 1
    for i, tok in enumerate(tokens):
        if tok == "-m" and i + 1 < len(tokens) and tokens[i + 1] == "pytest":
            return i + 2
        if i > 0 and Path(tok).name.lower() in ("pytest", "py.test"):
            return i + 1
    return None


def _rewrite_pytest_tokens(
    tokens: list[str],
    nodeids: tuple[str, ...],
    *,
    preserve_selectors: bool = False,
) -> list[str] | None:
    end = _find_pytest_token_end(tokens)
    if end is None:
        return None
    prefix = list(tokens[:end])
    rest = tokens[end:]
    kept_opts: list[str] = []
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "--":
            # Stop before existing positional targets; we replace them with exact nodeids.
            break
        if preserve_selectors and tok in _RESUME_UNSAFE_FLAGS:
            return None
        if not preserve_selectors and tok in _STRIP_VALUE_FLAGS:
            i += 2
            continue
        if not preserve_selectors and tok.startswith(("-k=", "-m=")):
            i += 1
            continue
        if tok.startswith("-"):
            kept_opts.append(tok)
            if tok in _PYTEST_VALUE_FLAGS and i + 1 < len(rest):
                kept_opts.append(rest[i + 1])
                i += 2
                continue
            i += 1
            continue
        # Positional argument (existing test file/directory/nodeid) -> drop so we never run full suite!
        i += 1
    return [*prefix, *kept_opts, "--", *nodeids]


def _split_shell_segments(script: str) -> list[tuple[str, str]]:
    """Split a shell script on top-level ``;`` and ``&&`` while preserving quotes."""
    segments: list[tuple[str, str]] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(script)
    while i < n:
        ch = script[i]
        if quote is not None:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                buf.append(script[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(ch)
            buf.append(script[i + 1])
            i += 2
            continue
        if ch == ";":
            segments.append(("".join(buf), ";"))
            buf = []
            i += 1
            continue
        if ch == "&" and i + 1 < n and script[i + 1] == "&":
            segments.append(("".join(buf), "&&"))
            buf = []
            i += 2
            continue
        buf.append(ch)
        i += 1
    segments.append(("".join(buf), ""))
    return segments


def _shell_token_quote(tok: str) -> str:
    # Preserve shell parameter expansions like `--basetemp="$d/pt"` verbatim when already safe.
    if "$" in tok and not any(ch in tok for ch in (";", "|", "&", "`", "\n", "\r")):
        return tok
    return shlex.quote(tok)


def _has_unquoted_shell_control(segment: str) -> bool:
    quote: str | None = None
    i = 0
    n = len(segment)
    while i < n:
        ch = segment[i]
        if quote is not None:
            if ch == "\\" and quote == '"' and i + 1 < n:
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch in ("|", "<", ">", "(", ")", "`", "\n", "\r"):
            return True
        i += 1
    return quote is not None


def _rewrite_shell_pytest_argv(
    argv: tuple[str, ...],
    nodeids: tuple[str, ...],
    *,
    preserve_selectors: bool = False,
) -> tuple[str, ...] | None:
    first_base = Path(argv[0]).name.lower()
    if first_base not in _SHELL_BINS:
        return None
    script_idx: int | None = None
    for i, tok in enumerate(argv):
        if tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:] and i + 1 < len(argv):
            script_idx = i + 1
            break
    if script_idx is None:
        return None
    script = argv[script_idx]
    segments = _split_shell_segments(script)
    matched_indices: list[tuple[int, list[str]]] = []
    for idx, (seg_text, _sep) in enumerate(segments):
        stripped = seg_text.strip()
        if not stripped:
            continue
        try:
            tokens = shlex.split(stripped, posix=True)
        except ValueError:
            continue
        if _find_pytest_token_end(tokens) is not None:
            matched_indices.append((idx, tokens))
    if len(matched_indices) != 1:
        return None
    seg_idx, tokens = matched_indices[0]
    if preserve_selectors and (
        _has_unquoted_shell_control(segments[seg_idx][0])
        or (tokens and tokens[0] in _SHELL_KEYWORDS)
    ):
        return None
    rewritten_tokens = _rewrite_pytest_tokens(tokens, nodeids, preserve_selectors=preserve_selectors)
    if rewritten_tokens is None:
        return None
    # Preserve raw `--flag="$var"` tokens from original segment if present.
    orig_raw = segments[seg_idx][0]
    raw_var_map = {
        t.replace('"', "").replace("'", ""): t
        for t in orig_raw.split()
        if "$" in t and t.startswith("-")
    }
    rendered = [raw_var_map.get(tok, _shell_token_quote(tok)) for tok in rewritten_tokens]
    rebuilt_parts: list[str] = []
    for idx, (seg_text, sep) in enumerate(segments):
        piece = " " + " ".join(rendered) if idx == seg_idx else seg_text
        rebuilt_parts.append(piece + sep)
    new_argv = list(argv)
    new_argv[script_idx] = "".join(rebuilt_parts).strip()
    return tuple(new_argv)


def rewrite_command_for_targeted_nodeids(
    cmd: CheckCommand,
    nodeids: tuple[str, ...],
    *,
    preserve_selectors: bool = False,
) -> CheckCommand | None:
    """Rewrite one pytest ``CheckCommand`` to run only ``nodeids``, or return None if not rewritable."""
    direct = _rewrite_pytest_tokens(list(cmd.argv), nodeids, preserve_selectors=preserve_selectors)
    if direct is not None:
        return replace(cmd, argv=tuple(direct))
    shell_rewritten = _rewrite_shell_pytest_argv(cmd.argv, nodeids, preserve_selectors=preserve_selectors)
    if shell_rewritten is not None:
        return replace(cmd, argv=shell_rewritten)
    return None


def apply_targeted_nodeids_to_run_spec(
    raw_spec: RunSpec,
    targeted_nodeids: Iterable[str],
    *,
    targeted_lane: str | None = None,
) -> RunSpec:
    """Restrict ``raw_spec`` to matching pytest lanes running ONLY ``targeted_nodeids`` (fail-closed)."""
    nodeids = validate_targeted_nodeids(targeted_nodeids)
    candidates = raw_spec.commands
    if targeted_lane is not None:
        lane_name = targeted_lane.strip()
        candidates = tuple(c for c in candidates if c.name == lane_name)
        if not candidates and re.fullmatch(r"(?:(?:fast|integration)-shard-[1-9][0-9]*|fast-domain-.+)", lane_name):
            # Targeted shards are generated dynamically and absent from a full-mode plan.
            family = normalize_lane_family(lane_name)
            candidates = tuple(c for c in raw_spec.commands if c.name == family)
        if not candidates:
            available = [c.name for c in raw_spec.commands]
            raise ValidationError(
                f"targeted lane {lane_name!r} not found in verification plan (available: {available}); "
                "refusing to fall back to full suite"
            )
    rewritten: list[CheckCommand] = []
    for cmd in candidates:
        updated = rewrite_command_for_targeted_nodeids(cmd, nodeids)
        if updated is not None:
            rewritten.append(updated)
    if not rewritten:
        lane_desc = f"lane {targeted_lane!r}" if targeted_lane else "configured verification lanes"
        raise ValidationError(
            f"no rewritable pytest command found in {lane_desc}; "
            "refusing to fall back to full suite rerun"
        )
    reasons = tuple(
        dict.fromkeys(
            (
                *raw_spec.reasons,
                "mode:targeted_rerun",
                *(f"targeted_lane:{c.name}" for c in rewritten),
                f"targeted_nodeids:{len(nodeids)}",
            )
        )
    )
    return replace(raw_spec, commands=tuple(rewritten), reasons=reasons)
