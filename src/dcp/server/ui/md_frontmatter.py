"""Conservative Markdown frontmatter / metadata extraction and structured card rendering."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from urllib.parse import quote as url_quote

from .common import _MD_FENCE_RE, _MD_HEADING_RE, _MD_HR_RE, _MD_UL_RE, _esc, _priority_badge, _render_safe_inline_md


_ACTIVE_ISSUE_TASK_MAP: ContextVar[Mapping[int | str, str] | None] = ContextVar(
    "_ACTIVE_ISSUE_TASK_MAP", default=None
)


def build_issue_task_map(tasks: Sequence[Mapping[str, object]]) -> dict[int, str]:
    """Build an `issue_number -> canonical task_id` lookup from project tasks."""
    out: dict[int, str] = {}
    for task in tasks:
        tid = str(task.get("task_id") or "").strip()
        if not tid:
            continue
        ctx = task.get("context")
        raw_num = task.get("issue_number")
        if raw_num is None and isinstance(ctx, Mapping):
            raw_num = ctx.get("issue_number")
        if isinstance(raw_num, bool) or raw_num is None:
            continue
        if isinstance(raw_num, int):
            num = raw_num
        elif isinstance(raw_num, str) and raw_num.strip().isdigit():
            num = int(raw_num.strip())
        else:
            continue
        if num > 0 and num not in out:
            out[num] = tid
    return out


@contextmanager
def frontmatter_issue_task_map(issue_task_map: Mapping[int | str, str] | None) -> Iterator[None]:
    """Bind an `issue_number -> task_id` mapping for nested frontmatter rendering."""
    token = _ACTIVE_ISSUE_TASK_MAP.set(issue_task_map)
    try:
        yield
    finally:
        _ACTIVE_ISSUE_TASK_MAP.reset(token)


@dataclass(frozen=True)
class FrontmatterEntry:
    """Single extracted frontmatter metadata field."""

    key: str
    label: str
    raw_value: str
    items: tuple[str, ...] = ()


_CANONICAL_LABELS: dict[str, str] = {
    "priority": "优先级",
    "depends_on": "前置依赖",
    "owned_paths": "涉及路径",
    "labels": "标签",
    "milestone": "里程碑",
    "track": "轨道",
    "goal": "目标",
    "status": "状态",
    "owner": "负责人",
}

_KNOWN_KEY_ALIASES: dict[str, str] = {
    "priority": "priority",
    "prio": "priority",
    "优先级": "priority",
    "depends on": "depends_on",
    "depends": "depends_on",
    "dependencies": "depends_on",
    "blocked by": "depends_on",
    "前置依赖": "depends_on",
    "依赖": "depends_on",
    "owned paths": "owned_paths",
    "owned path": "owned_paths",
    "paths": "owned_paths",
    "scope paths": "owned_paths",
    "涉及路径": "owned_paths",
    "占用路径": "owned_paths",
    "允许修改路径": "owned_paths",
    "labels": "labels",
    "label": "labels",
    "tags": "labels",
    "tag": "labels",
    "标签": "labels",
    "milestone": "milestone",
    "里程碑": "milestone",
    "track": "track",
    "轨道": "track",
    "goal": "goal",
    "goals": "goal",
    "goal id": "goal",
    "目标": "goal",
    "status": "status",
    "state": "status",
    "状态": "status",
    "owner": "owner",
    "assignee": "owner",
    "assignees": "owner",
    "负责人": "owner",
}

_STRONG_KEYS: frozenset[str] = frozenset({"priority", "depends_on", "owned_paths", "labels", "milestone", "track"})
_SOFT_KEYS: frozenset[str] = frozenset({"goal", "status", "owner"})
_LIST_KEYS: frozenset[str] = frozenset({"depends_on", "owned_paths", "labels"})
_CLEAR_SENTINELS: frozenset[str] = frozenset({"none", "n/a", "null", "~", "无", "空", "-"})

_YAML_FENCE_OPEN_RE = re.compile(r"^---[ \t]*$")
_YAML_FENCE_CLOSE_RE = re.compile(r"^(?:---|\.\.\.)[ \t]*$")
_YAML_KEY_LINE_RE = re.compile(r"^([A-Za-z_\u4e00-\u9fff][A-Za-z0-9 _\u4e00-\u9fff-]{0,31})[ \t]*:[ \t]*(.*)$")
_YAML_LIST_ITEM_RE = re.compile(r"^[ \t]*-[ \t]+(.+?)[ \t]*$")

_META_LINE_RE = re.compile(
    r"^[ ]{0,3}"
    r"(?:(?P<bullet>[-*+])[ \t]+)?"
    r"(?:"
    r"(?P<bold>\*\*|__)(?P<key_b>[^:*_\n]+?)(?:(?P<colon_in>[:：])[ \t]*(?P=bold)|(?P=bold)[ \t]*(?P<colon_out>[:：]))"
    r"|"
    r"(?P<key_p>[^:*_\n]+?)[ \t]*(?P<colon_p>[:：])"
    r")"
    r"[ \t]*(?P<val>.*)$"
)

_DCP_MARKER_LINE_RE = re.compile(r"^\s*<!--\s*dcp-task\s*:[^>]+-->\s*$")
_PRIO_TOKEN_RE = re.compile(r"^(?:priority[:/])?(p[0-3])(?:\s+(.*))?$", re.IGNORECASE)
_PRIO_WORD_MAP: dict[str, str] = {
    "critical": "prio-p0",
    "urgent": "prio-p0",
    "high": "prio-p1",
    "medium": "prio-p2",
    "normal": "prio-p2",
    "low": "prio-p3",
}
_HASH_ISSUE_RE = re.compile(r"^#(\d+)$")
_SAFE_TASK_ID_RE = re.compile(r"^(?=.*[\d_-])[A-Za-z](?:[A-Za-z0-9._-]{0,62}[A-Za-z0-9])?$")

_DEPS_VISIBLE_LIMIT = 6
_PATHS_VISIBLE_LIMIT = 4
_LABELS_VISIBLE_LIMIT = 6


def _normalize_key_lookup(raw_key: str) -> str:
    cleaned = re.sub(r"[\s_-]+", " ", raw_key.strip()).lower()
    return cleaned


def _canonicalize_known_key(raw_key: str) -> tuple[str, str] | None:
    norm = _normalize_key_lookup(raw_key)
    canon = _KNOWN_KEY_ALIASES.get(norm)
    if not canon:
        return None
    return canon, _CANONICAL_LABELS[canon]


def _strip_matching_quotes(text: str, *, include_backtick: bool = False) -> str:
    s = text.strip()
    quotes = ("'", '"', "`") if include_backtick else ("'", '"')
    if len(s) >= 2 and s[0] == s[-1] and s[0] in quotes:
        inner = s[1:-1]
        if s[0] not in inner:
            return inner.strip()
    return s


def _parse_yaml_inline_list(val: str) -> list[str] | None:
    s = val.strip()
    if not (s.startswith("[") and s.endswith("]")):
        return None
    inner = s[1:-1].strip()
    if not inner:
        return []
    out: list[str] = []
    for part in re.split(r"[,，]+", inner):
        item = _strip_matching_quotes(part)
        if item:
            out.append(item)
    return out


def _extract_leading_yaml(lines: list[str]) -> tuple[list[FrontmatterEntry], list[str]] | None:
    n = len(lines)
    idx = 0
    while idx < n and not lines[idx].strip():
        idx += 1
    if idx >= n or not _YAML_FENCE_OPEN_RE.match(lines[idx]):
        return None

    close_idx = -1
    for j in range(idx + 1, n):
        if _YAML_FENCE_CLOSE_RE.match(lines[j]):
            close_idx = j
            break
    if close_idx < 0:
        return None

    block = lines[idx + 1 : close_idx]
    parsed_raw: list[tuple[str, str, list[str]]] = []
    cur_idx = -1
    for raw_ln in block:
        if not raw_ln.strip():
            continue
        if raw_ln.lstrip().startswith("#"):
            # Reject markdown headings (`## ...`) or comment before any YAML key
            if raw_ln.lstrip().startswith("##") or not parsed_raw:
                return None
            continue
        m_item = _YAML_LIST_ITEM_RE.match(raw_ln)
        if m_item and cur_idx >= 0 and not parsed_raw[cur_idx][1]:
            item_val = _strip_matching_quotes(m_item.group(1))
            if item_val:
                parsed_raw[cur_idx][2].append(item_val)
            continue
        m_key = _YAML_KEY_LINE_RE.match(raw_ln)
        if not m_key:
            return None
        raw_k = m_key.group(1).strip()
        if len(raw_k.split()) > 3:
            return None
        raw_v = m_key.group(2).strip()
        inline_list = _parse_yaml_inline_list(raw_v)
        if inline_list is not None:
            parsed_raw.append((raw_k, ", ".join(inline_list), inline_list))
        else:
            parsed_raw.append((raw_k, _strip_matching_quotes(raw_v), []))
        cur_idx = len(parsed_raw) - 1

    if not parsed_raw:
        return None

    entries: list[FrontmatterEntry] = []
    for raw_k, scalar_v, list_items in parsed_raw:
        known = _canonicalize_known_key(raw_k)
        if known:
            canon_k, label = known
        else:
            canon_k = re.sub(r"[\s-]+", "_", raw_k.strip().lower())
            label = raw_k.strip()
        val_str = scalar_v if scalar_v else ", ".join(list_items)
        entries.append(FrontmatterEntry(key=canon_k, label=label, raw_value=val_str, items=tuple(list_items)))

    rest = lines[close_idx + 1 :]
    while rest and not rest[0].strip():
        rest = rest[1:]
    return entries, rest


def _compute_fence_mask(lines: list[str]) -> list[bool]:
    mask = [False] * len(lines)
    open_char = ""
    open_len = 0
    for i, ln in enumerate(lines):
        m = _MD_FENCE_RE.match(ln)
        if not open_char:
            if m:
                open_char = m.group(1)[0]
                open_len = len(m.group(1))
                mask[i] = True
        else:
            mask[i] = True
            if m and m.group(1)[0] == open_char and len(m.group(1)) >= open_len and not m.group(2).strip():
                open_char = ""
                open_len = 0
    return mask


@dataclass(frozen=True)
class _ParsedMetaLine:
    entry: FrontmatterEntry
    has_bullet: bool


def _is_soft_prose_sentence(val: str) -> bool:
    s = val.strip()
    if len(s) > 80:
        return True
    if "。" in s or ". " in s or "! " in s or "? " in s:
        return True
    return False


def _parse_known_meta_line(line: str) -> _ParsedMetaLine | None:
    if not line or not line.strip():
        return None
    if _MD_HEADING_RE.match(line):
        return None
    m = _META_LINE_RE.match(line)
    if not m:
        return None
    raw_key = (m.group("key_b") or m.group("key_p") or "").strip()
    raw_val = (m.group("val") or "").strip()
    if not raw_key or not raw_val:
        return None
    known = _canonicalize_known_key(raw_key)
    if not known:
        return None
    canon_k, label = known
    if canon_k in _SOFT_KEYS and _is_soft_prose_sentence(raw_val):
        return None
    inline_list = _parse_yaml_inline_list(raw_val)
    if inline_list is not None:
        entry = FrontmatterEntry(key=canon_k, label=label, raw_value=", ".join(inline_list), items=tuple(inline_list))
    else:
        entry = FrontmatterEntry(key=canon_k, label=label, raw_value=_strip_matching_quotes(raw_val))
    return _ParsedMetaLine(entry=entry, has_bullet=bool(m.group("bullet")))


def _is_block_boundary_line(line: str) -> bool:
    return (not line.strip()) or bool(_MD_HR_RE.match(line)) or bool(_MD_HEADING_RE.match(line))


def _extract_leading_plain_meta(lines: list[str]) -> tuple[list[FrontmatterEntry], list[str]]:
    n = len(lines)
    if n == 0:
        return [], lines
    fence_mask = _compute_fence_mask(lines)
    start = 0
    while start < n and not lines[start].strip():
        start += 1
    if start >= n or fence_mask[start]:
        return [], lines

    parsed: list[_ParsedMetaLine] = []
    end = start - 1
    idx = start
    while idx < n:
        if fence_mask[idx]:
            break
        if not lines[idx].strip():
            # Bridge a single blank line only when followed immediately by another known metadata line
            if idx + 1 < n and not fence_mask[idx + 1] and _parse_known_meta_line(lines[idx + 1]) is not None:
                idx += 1
                continue
            break
        pm = _parse_known_meta_line(lines[idx])
        if pm is None:
            break
        parsed.append(pm)
        end = idx
        idx += 1

    if not parsed:
        return [], lines

    next_idx = end + 1
    is_separated_below = next_idx >= n or _is_block_boundary_line(lines[next_idx])
    has_bullet = any(p.has_bullet for p in parsed)
    if has_bullet and next_idx < n and _MD_UL_RE.match(lines[next_idx]):
        return [], lines
    if not is_separated_below:
        if len(parsed) < 2 or not any(p.entry.key in _STRONG_KEYS for p in parsed):
            return [], lines
    elif len(parsed) == 1 and parsed[0].entry.key in _SOFT_KEYS:
        if _is_soft_prose_sentence(parsed[0].entry.raw_value):
            return [], lines

    rest = lines[next_idx:]
    while rest and not rest[0].strip():
        rest = rest[1:]
    # Strip an orphaned decorative horizontal rule right below extracted leading metadata
    if rest and _MD_HR_RE.match(rest[0]) and any(ln.strip() for ln in rest[1:]):
        rest = rest[1:]
        while rest and not rest[0].strip():
            rest = rest[1:]
    return [p.entry for p in parsed], rest


def _extract_trailing_plain_meta(lines: list[str]) -> tuple[list[FrontmatterEntry], list[str]]:
    n = len(lines)
    if n == 0:
        return [], lines
    fence_mask = _compute_fence_mask(lines)
    end = n - 1
    trailing_markers: list[str] = []
    while end >= 0:
        if not lines[end].strip():
            end -= 1
            continue
        if not fence_mask[end] and _DCP_MARKER_LINE_RE.match(lines[end]):
            trailing_markers.append(lines[end])
            end -= 1
            continue
        break
    if end < 0 or fence_mask[end]:
        return [], lines

    parsed_rev: list[_ParsedMetaLine] = []
    start = end + 1
    idx = end
    while idx >= 0:
        if fence_mask[idx]:
            break
        if not lines[idx].strip():
            if idx - 1 >= 0 and not fence_mask[idx - 1] and _parse_known_meta_line(lines[idx - 1]) is not None:
                idx -= 1
                continue
            break
        pm = _parse_known_meta_line(lines[idx])
        if pm is None:
            break
        parsed_rev.append(pm)
        start = idx
        idx -= 1

    if not parsed_rev:
        return [], lines

    parsed = list(reversed(parsed_rev))
    prev_idx = start - 1
    is_separated_above = prev_idx < 0 or _is_block_boundary_line(lines[prev_idx])
    has_bullet = any(p.has_bullet for p in parsed)
    if has_bullet and prev_idx >= 0 and _MD_UL_RE.match(lines[prev_idx]):
        return [], lines
    if not is_separated_above:
        if len(parsed) < 2 or not any(p.entry.key in _STRONG_KEYS for p in parsed):
            return [], lines
    elif len(parsed) == 1 and parsed[0].entry.key in _SOFT_KEYS:
        if _is_soft_prose_sentence(parsed[0].entry.raw_value):
            return [], lines

    kept = lines[:start]
    while kept and not kept[-1].strip():
        kept.pop()
    # Strip an orphaned decorative horizontal rule right above extracted trailing metadata
    if kept and _MD_HR_RE.match(kept[-1]) and any(ln.strip() for ln in kept[:-1]):
        kept.pop()
        while kept and not kept[-1].strip():
            kept.pop()
    if trailing_markers and kept:
        kept.extend(["", *reversed(trailing_markers)])
    return [p.entry for p in parsed], kept


def _merge_entries(entries: Sequence[FrontmatterEntry]) -> list[FrontmatterEntry]:
    merged: dict[str, FrontmatterEntry] = {}
    order: list[str] = []
    for entry in entries:
        if entry.key not in merged:
            merged[entry.key] = entry
            order.append(entry.key)
            continue
        prev = merged[entry.key]
        if entry.key in _LIST_KEYS:
            prev_items = prev.items or ((prev.raw_value,) if prev.raw_value else ())
            new_items = entry.items or ((entry.raw_value,) if entry.raw_value else ())
            combined: list[str] = []
            for tok in (*prev_items, *new_items):
                if tok and tok not in combined:
                    combined.append(tok)
            merged[entry.key] = FrontmatterEntry(
                key=prev.key,
                label=prev.label,
                raw_value=", ".join(combined),
                items=tuple(combined),
            )
        elif not prev.raw_value and entry.raw_value:
            merged[entry.key] = entry
    return [merged[k] for k in order]


def _extract_standalone_meta_block(lines: list[str]) -> tuple[list[FrontmatterEntry], list[str]]:
    """Extract the first standalone canonical metadata paragraph inside a document.

    Handles tasks that begin with a prepend banner or horizontal rule followed by a
    blank-line-bounded metadata block (`Priority:`, `Depends on:`, `Owned paths:`, ...),
    while staying conservative: every line in the paragraph must be a known metadata key,
    outside fenced code blocks, with >= 2 distinct canonical keys including >= 1 strong key.
    """
    n = len(lines)
    if n < 2:
        return [], lines
    fence_mask = _compute_fence_mask(lines)

    idx = 0
    while idx < n:
        if fence_mask[idx] or _is_block_boundary_line(lines[idx]):
            idx += 1
            continue
        start = idx
        while idx < n and not fence_mask[idx] and not _is_block_boundary_line(lines[idx]):
            idx += 1
        end = idx - 1  # inclusive

        # Require clean boundaries around the candidate paragraph
        prev_ok = start == 0 or _is_block_boundary_line(lines[start - 1])
        next_ok = end + 1 >= n or _is_block_boundary_line(lines[end + 1])
        if not (prev_ok and next_ok):
            continue

        parsed: list[_ParsedMetaLine] = []
        all_meta = True
        for j in range(start, end + 1):
            pm = _parse_known_meta_line(lines[j])
            if pm is None:
                all_meta = False
                break
            parsed.append(pm)
        if not all_meta or len(parsed) < 2:
            continue

        distinct_keys = {p.entry.key for p in parsed}
        if len(distinct_keys) < 2 or not any(k in _STRONG_KEYS for k in distinct_keys):
            continue

        if any(p.has_bullet for p in parsed):
            if (start > 0 and _MD_UL_RE.match(lines[start - 1])) or (
                end + 1 < n and _MD_UL_RE.match(lines[end + 1])
            ):
                continue

        before = list(lines[:start])
        after = list(lines[end + 1 :])
        while before and not before[-1].strip():
            before.pop()
        while after and not after[0].strip():
            after.pop(0)
        # Drop an orphaned decorative horizontal rule only if nothing remains on one side
        if not before and after and _MD_HR_RE.match(after[0]) and any(ln.strip() for ln in after[1:]):
            after.pop(0)
            while after and not after[0].strip():
                after.pop(0)
        if not after and before and _MD_HR_RE.match(before[-1]) and any(ln.strip() for ln in before[:-1]):
            before.pop()
            while before and not before[-1].strip():
                before.pop()

        if before and after:
            kept = before + [""] + after
        else:
            kept = before or after
        return [p.entry for p in parsed], kept

    return [], lines


def split_markdown_frontmatter(raw_text: str) -> tuple[list[FrontmatterEntry], str]:
    """Extract leading YAML or leading/trailing/standalone metadata blocks while preserving prose body."""
    raw = str(raw_text or "")
    if not raw.strip():
        return [], raw

    normalized = raw.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    entries: list[FrontmatterEntry] = []

    yaml_res = _extract_leading_yaml(lines)
    if yaml_res is not None:
        yaml_entries, lines = yaml_res
        entries.extend(yaml_entries)
    else:
        lead_entries, lines = _extract_leading_plain_meta(lines)
        entries.extend(lead_entries)

    trail_entries, lines = _extract_trailing_plain_meta(lines)
    entries.extend(trail_entries)

    if not entries:
        mid_entries, lines = _extract_standalone_meta_block(lines)
        entries.extend(mid_entries)

    if not entries:
        return [], raw

    cleaned_body = "\n".join(lines).strip("\n")
    return _merge_entries(entries), cleaned_body


def _split_list_tokens(entry: FrontmatterEntry, *, split_whitespace: bool = False) -> list[str]:
    seeds = list(entry.items) if entry.items else ([entry.raw_value] if entry.raw_value else [])
    tokens: list[str] = []
    seen: set[str] = set()
    sep_pat = r"[,;，、\s]+" if split_whitespace else r"[,;，、]+"
    for seed in seeds:
        for chunk in re.split(sep_pat, str(seed or "")):
            tok = chunk.strip().strip("`'\"")
            if not tok or tok.lower() in _CLEAR_SENTINELS:
                continue
            if tok not in seen:
                seen.add(tok)
                tokens.append(tok)
    return tokens


def _split_path_tokens(entry: FrontmatterEntry) -> list[str]:
    seeds = list(entry.items) if entry.items else ([entry.raw_value] if entry.raw_value else [])
    tokens: list[str] = []
    seen: set[str] = set()
    for seed in seeds:
        chunks = [c.strip() for c in re.split(r"[,;，、]+", str(seed or "")) if c.strip()]
        expanded: list[str] = []
        for ch in chunks:
            parts = ch.split()
            if len(parts) > 1 and all(("/" in p or "." in p) for p in parts):
                expanded.extend(parts)
            else:
                expanded.append(ch)
        for item in expanded:
            tok = item.strip().strip("`'\"")
            if not tok or tok.lower() in _CLEAR_SENTINELS:
                continue
            if tok not in seen:
                seen.add(tok)
                tokens.append(tok)
    return tokens


def _render_overflow_chips(chips: list[str], *, limit: int, more_label: str) -> str:
    if len(chips) <= limit:
        return f'<div class="fm-chips">{"".join(chips)}</div>'
    head = "".join(chips[:limit])
    tail = "".join(chips[limit:])
    extra = len(chips) - limit
    return (
        f'<div class="fm-chips">{head}</div>'
        f'<details class="detail-inline-more fm-more"><summary>+ 其余 {extra} {_esc(more_label)}</summary>'
        f'<div class="fm-chips">{tail}</div></details>'
    )


def _render_priority_value(raw_value: str) -> str:
    val = _strip_matching_quotes(raw_value, include_backtick=True)
    if not val or val.lower() in _CLEAR_SENTINELS:
        return '<span class="fm-empty">无</span>'
    m_p = _PRIO_TOKEN_RE.match(val)
    if m_p:
        code = m_p.group(1).upper()
        cls = f"prio-{code.lower()}"
        tail = (m_p.group(2) or "").strip()
        tail_html = f' <span class="fm-val-note">{_esc(tail)}</span>' if tail else ""
        return f'<span class="badge {cls} fm-prio-badge">{_esc(code)}</span>{tail_html}'
    if val.isdigit():
        num = int(val)
        p_lbl, p_cls = _priority_badge(num)
        return f'<span class="badge {p_cls} fm-prio-badge" title="优先级值：{_esc(val)}">{_esc(p_lbl)}</span>'
    word_cls = _PRIO_WORD_MAP.get(val.lower())
    if word_cls:
        return f'<span class="badge {word_cls} fm-prio-badge">{_esc(val)}</span>'
    return f'<span class="badge prio-p3 fm-prio-badge">{_esc(val)}</span>'


def _resolve_issue_task_id(
    num: int,
    *,
    issue_task_map: Mapping[int | str, str] | None = None,
    state_map: Mapping[str, str],
) -> str | None:
    if issue_task_map:
        for key in (num, str(num), f"#{num}"):
            mapped = issue_task_map.get(key)
            if mapped is not None and str(mapped).strip():
                return str(mapped).strip()
    gh_id = f"gh-{num}"
    if gh_id in state_map:
        return gh_id
    return None


def _render_depends_value(
    entry: FrontmatterEntry,
    *,
    task_state_map: Mapping[str, str] | None = None,
    issue_task_map: Mapping[int | str, str] | None = None,
) -> tuple[str, int]:
    tokens = _split_list_tokens(entry, split_whitespace=True)
    if not tokens:
        return '<span class="fm-empty">无</span>', 0
    state_map = task_state_map or {}
    active_issue_map = issue_task_map if issue_task_map is not None else _ACTIVE_ISSUE_TASK_MAP.get()
    chips: list[str] = []
    for tok in tokens:
        clean_tok = tok.rstrip(".,;:。；")
        m_hash = _HASH_ISSUE_RE.match(clean_tok)
        issue_attr = ""
        if m_hash:
            num = int(m_hash.group(1))
            display = f"#{num}"
            issue_attr = f' data-dep-issue="{num}"'
            resolved = _resolve_issue_task_id(num, issue_task_map=active_issue_map, state_map=state_map)
            jump_id = resolved if resolved else display
        elif _SAFE_TASK_ID_RE.match(clean_tok):
            jump_id = clean_tok
            display = clean_tok
        else:
            chips.append(f'<span class="chip fm-dep-text">{_esc(tok)}</span>')
            continue
        extra_cls = ""
        tip = f"跳转到任务 {display}"
        if jump_id in state_map:
            if state_map[jump_id] == "done":
                extra_cls = " chip-dep-done"
                tip = f"跳转到任务 {display}（已完成）"
            else:
                extra_cls = " chip-dep-wait"
                tip = f"跳转到任务 {display}（待完成）"
        href = f"?view=tasks&task={url_quote(jump_id, safe='')}"
        chips.append(
            f'<a href="{_esc(href)}" class="chip fm-dep-chip js-jump-task{extra_cls}" '
            f'data-jump-task-id="{_esc(jump_id)}"{issue_attr} title="{_esc(tip)}">{_esc(display)}</a>'
        )
    return _render_overflow_chips(chips, limit=_DEPS_VISIBLE_LIMIT, more_label="项依赖"), len(chips)


def _render_paths_value(entry: FrontmatterEntry) -> tuple[str, int]:
    tokens = _split_path_tokens(entry)
    if not tokens:
        return '<span class="fm-empty">无</span>', 0
    chips = [f'<code class="path-chip fm-path-chip">{_esc(path)}</code>' for path in tokens]
    return _render_overflow_chips(chips, limit=_PATHS_VISIBLE_LIMIT, more_label="条路径"), len(chips)


def _render_labels_value(entry: FrontmatterEntry) -> tuple[str, int]:
    tokens = _split_list_tokens(entry, split_whitespace=False)
    if not tokens:
        return '<span class="fm-empty">无</span>', 0
    chips = [f'<span class="chip fm-label-chip">{_esc(lbl)}</span>' for lbl in tokens]
    return _render_overflow_chips(chips, limit=_LABELS_VISIBLE_LIMIT, more_label="个标签"), len(chips)


def _render_generic_value(entry: FrontmatterEntry) -> tuple[str, int, bool]:
    if entry.items:
        clean_items = [it for it in entry.items if it and it.lower() not in _CLEAR_SENTINELS]
        if not clean_items:
            return '<span class="fm-empty">无</span>', 0, False
        chips = [f'<span class="chip fm-label-chip">{_esc(it)}</span>' for it in clean_items]
        is_wide = len(clean_items) > 2 or sum(len(it) for it in clean_items) > 36
        return _render_overflow_chips(chips, limit=_LABELS_VISIBLE_LIMIT, more_label="项"), len(clean_items), is_wide
    val = entry.raw_value.strip()
    if not val or val.lower() in _CLEAR_SENTINELS:
        return '<span class="fm-empty">无</span>', 0, False
    is_wide = len(val) > 36
    return f'<span class="fm-val">{_render_safe_inline_md(val)}</span>', 0, is_wide


def render_markdown_frontmatter_html(
    entries: Sequence[FrontmatterEntry],
    *,
    task_state_map: Mapping[str, str] | None = None,
    issue_task_map: Mapping[int | str, str] | None = None,
    standalone: bool = False,
) -> str:
    """Render extracted frontmatter entries into a structured, XSS-safe, CSP-strict card."""
    if not entries:
        return ""

    compact_rows: list[str] = []
    wide_rows: list[str] = []

    for entry in entries:
        count = 0
        is_wide = False
        if entry.key == "priority":
            val_html = _render_priority_value(entry.raw_value)
        elif entry.key == "depends_on":
            val_html, count = _render_depends_value(
                entry,
                task_state_map=task_state_map,
                issue_task_map=issue_task_map,
            )
            is_wide = True
        elif entry.key == "owned_paths":
            val_html, count = _render_paths_value(entry)
            is_wide = True
        elif entry.key == "labels":
            val_html, count = _render_labels_value(entry)
            is_wide = True
        else:
            val_html, count, is_wide = _render_generic_value(entry)

        cnt_html = f'<span class="fm-count">{count}</span>' if count > 1 else ""
        item_cls = "fm-item fm-item-wide" if is_wide else "fm-item"
        row_html = (
            f'<div class="{item_cls}" data-fm-key="{_esc(entry.key)}">'
            f'<dt><span class="fm-label">{_esc(entry.label)}</span>{cnt_html}</dt>'
            f"<dd>{val_html}</dd>"
            "</div>"
        )
        if is_wide:
            wide_rows.append(row_html)
        else:
            compact_rows.append(row_html)

    card_cls = "detail-md-frontmatter is-standalone" if standalone else "detail-md-frontmatter"
    rows_html = "".join(compact_rows) + "".join(wide_rows)
    return (
        f'<div class="{card_cls}" aria-label="文档元数据">'
        '<div class="fm-head">'
        '<span class="fm-head-title">文档元数据</span>'
        f'<span class="fm-head-count">{len(entries)} 项</span>'
        "</div>"
        f'<dl class="fm-grid">{rows_html}</dl>'
        "</div>"
    )
