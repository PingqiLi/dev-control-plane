"""Solution card parsing, repository indexes and task projection."""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import threading
import time
from collections import Counter, OrderedDict
from collections.abc import Callable, Collection, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any

from dcp.core.domain_map import DomainMap, domain_id
from dcp.core.errors import ValidationError
from dcp.core.projects import ProjectSpec, is_compound_subfeature_enabled, resolve_compound_config
from dcp.core.schema import require, sha256_json
from dcp.core.tasks import TERMINAL_TASK_STATES, TaskRecord
from dcp.core.tasks.path_inputs import PathEvidence

from ..domain_map import attribute_card, read_domain_map
from ..path_evidence import opening_paths
from .relevance import MATCH_KINDS, relevance
from .checks import author_check, check_ref, safe_guard_path

COMPOUND_CARD_STATUSES: tuple[str, ...] = ("active", "mechanized", "superseded", "draft")
_DAY = 86400

# At least two concrete segments, or a single filename with an extension.
_NARROW_PATH = (
    r"^(?!.*[\\*?\[\]\x00-\x1f\x7f-\x9f])(?!.*(?:^|/)\.\.(?:/|$))"
    r"(?:\./)*(?!\.{1,2}(?:/|$))(?!.*\/\.(?:/|$))"
    r"(?:[^/]+(?:/[^/]+)+/?|[^/.][^/]*\.[^/.]+)$"
)


def is_narrow_compound_path(path: str) -> bool:
    return isinstance(path, str) and bool(path.strip()) and re.fullmatch(_NARROW_PATH, path) is not None


def _iso_timestamp(value: str) -> float:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\d(?:[Tt ].+)?", value):
        raise ValueError("expected an ISO date or datetime")
    dt = datetime.fromisoformat(value)
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).timestamp()


@dataclass(frozen=True)
class CompoundCard:
    card_id: str
    rel_path: str
    status: str
    mechanism: str
    check: str
    applies_to_paths: tuple[str, ...]
    verified_at: str
    expires_at: str | None = None
    evidence_tasks: tuple[str, ...] = ()
    owner: str | None = None
    guard_test: str | None = None
    superseded_by: str | None = None
    code_anchors: tuple[str, ...] = ()
    summary: str = ""
    card_version: str | None = None
    title: str | None = None
    plain_summary: str | None = None
    trigger: str | None = None
    expected: str | None = None
    domain: str | None = None
    related_domains: tuple[str, ...] = ()
    topics: tuple[str, ...] = ()
    domain_basis: str | None = None

    def missing_human_fields(self) -> list[str]:
        missing: list[str] = []
        if not (self.title or "").strip():
            missing.append("title")
        if not (self.plain_summary or "").strip():
            missing.append("plain_summary")
        return missing

    def is_expired(self, now: float | None = None, *, default_review_days: int = 30) -> bool:
        expiry = (_iso_timestamp(self.expires_at) if self.expires_at is not None
                  else _iso_timestamp(self.verified_at) + default_review_days * _DAY)
        return (time.time() if now is None else now) >= expiry

    def to_dict(self) -> dict[str, Any]:
        fields = asdict(self)
        for key in ("applies_to_paths", "evidence_tasks", "code_anchors", "related_domains", "topics"):
            fields[key] = list(fields[key])
        return fields


# Parse the deliberately small frontmatter grammar. Tokenize quoted scalars before
# interpreting commas or comments so neither character changes quoted prose.
_QUOTED = re.compile(r"'(?:[^']|'')*'" + "|" + r'"(?:[^"\\]|\\.)*"')


def _scalar(text: str, *, inline: bool = False) -> tuple[Any, str]:
    text = text.lstrip()
    if text.startswith(("'", '"')):
        token = _QUOTED.match(text)
        require(token is not None, "unterminated quoted scalar")
        raw = token.group()
        value = raw[1:-1].replace("''", "'") if raw.startswith("'") else json.loads(raw)
        value.encode("utf-8")  # Reject unpaired surrogates in quoted escapes.
        return value, text[token.end():].lstrip()
    stop = re.search(r"(?:^|\s)#|[,\]]" if inline else r"(?:^|\s)#", text)
    end = stop.start() if stop else len(text)
    value = text[:end].strip()
    rest = text[end:].lstrip()
    if value.lower() in ("null", "~"):
        return None, rest
    if value.lower() in ("true", "false"):
        return value.lower() == "true", rest
    if re.fullmatch(r"[-+]?\d+", value):
        return int(value), rest
    if re.fullmatch(r"[-+]?\d+\.\d+", value):
        return float(value), rest
    require(bool(value) and not value.startswith(("[", "{")), "expected a text scalar")
    return value, rest


def _frontmatter_value(text: str) -> Any:
    text = text.strip()
    if text.startswith("["):
        rest = text[1:].lstrip()
        value = []
        while not rest.startswith("]"):
            item, rest = _scalar(rest, inline=True)
            value.append(item)
            if rest.startswith("]"):
                break
            require(rest.startswith(","), "expected comma or closing bracket in list")
            rest = rest[1:].lstrip()
        rest = rest[1:].lstrip()
    else:
        value, rest = _scalar(text)
    require(not rest or rest.startswith("#"), "unexpected text after frontmatter value")
    return value


def parse_compound_card_markdown(
    text: str, *, rel_path: str, default_review_days: int = 30, require_human_summary: bool = False,
) -> tuple[CompoundCard | None, list[str]]:
    try:
        require(isinstance(text, str), "card must be Markdown text")
        lines = text.splitlines()
        require(bool(lines) and lines[0].rstrip() == "---", "missing opening frontmatter delimiter")
        end = next((i for i in range(1, len(lines)) if lines[i].rstrip() == "---"), None)
        require(end is not None, "missing closing frontmatter delimiter")
        fields: dict[str, Any] = {}
        list_key = None
        for line in lines[1:end]:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("- "):
                require(list_key is not None, "unexpected block list item")
                fields[list_key].append(_frontmatter_value(stripped[2:]))
                continue
            entry = re.fullmatch(r"([A-Za-z_][\w-]*):(?:\s+(.*))?", line.rstrip())
            require(entry is not None, "expected a frontmatter key and value")
            key, raw = entry.groups()
            require(key not in fields, f"duplicate field: {key}")
            list_key = key if not raw or raw.startswith("#") else None
            fields[key] = [] if list_key else _frontmatter_value(raw)
        for key in ("id", "status", "mechanism", "check", "verified_at"):
            require(isinstance(fields.get(key), str) and fields[key].strip(), f"{key} must be non-empty text")
        require(fields["status"] in COMPOUND_CARD_STATUSES, "invalid status")
        for key, cap in (("mechanism", 300), ("check", 400)):
            require(len(fields[key]) <= cap, f"{key} exceeds {cap} characters")
        for key, cap in (("title", 160), ("plain_summary", 400)):
            if key in fields and fields[key] is not None:
                require(isinstance(fields[key], str) and fields[key].strip(), f"{key} must be non-empty text")
                fields[key] = fields[key].strip()
                require(len(fields[key]) <= cap, f"{key} exceeds {cap} characters")
            elif require_human_summary:
                require(False, f"{key} must be non-empty text")
        for key in ("trigger", "expected"):
            if fields.get(key) is not None:
                value = fields[key]
                require(isinstance(value, str) and value.strip() and len(value) <= 240,
                        f"{key} must be non-empty text of at most 240 characters")
        paths = fields.get("applies_to_paths")
        require(isinstance(paths, list) and paths and all(is_narrow_compound_path(p) for p in paths),
                "applies_to_paths must contain only narrow paths")
        _iso_timestamp(fields["verified_at"])
        if fields.get("expires_at") is not None:
            _iso_timestamp(fields["expires_at"])
        for key in ("owner", "guard_test", "superseded_by"):
            require(key not in fields or isinstance(fields[key], str), f"{key} must be text")
        for key in ("evidence_tasks", "code_anchors"):
            items = fields.get(key, [])
            require(isinstance(items, list) and all(isinstance(i, str) for i in items),
                    f"{key} must be a list of strings")
        primary = domain_id(fields["domain"]) if "domain" in fields else None
        for key in ("related_domains", "topics"):
            items = fields.get(key, [])
            require(isinstance(items, list) and len(items) <= 32 and all(
                isinstance(i, str) and i.strip() and len(i) <= 64 for i in items
            ), f"{key} must be a list of up to 32 short strings")
        related = tuple(dict.fromkeys(domain_id(d) for d in fields.get("related_domains", ())))
        require(primary not in related, "primary domain cannot be a related domain")
        return CompoundCard(
            domain=primary, related_domains=related, topics=tuple(dict.fromkeys(fields.get("topics", ()))),
            card_id=fields["id"], rel_path=rel_path, status=fields["status"],
            mechanism=fields["mechanism"], check=fields["check"], verified_at=fields["verified_at"],
            applies_to_paths=tuple(paths), expires_at=fields.get("expires_at"),
            owner=fields.get("owner"), guard_test=fields.get("guard_test"),
            superseded_by=fields.get("superseded_by"), evidence_tasks=tuple(fields.get("evidence_tasks", ())),
            code_anchors=tuple(fields.get("code_anchors", ())),
            card_version=hashlib.sha256(text.encode("utf-8")).hexdigest(),
            summary="\n".join(lines[end + 1:]).strip()[:300],
            title=fields.get("title"),
            plain_summary=fields.get("plain_summary"), trigger=fields.get("trigger"), expected=fields.get("expected"),
        ), []
    except (ValidationError, ValueError, OverflowError) as exc:
        return None, [str(exc)]


_CARD_CACHE: OrderedDict[tuple, tuple] = OrderedDict()
_CACHE_LOCK = threading.Lock()


def clear_compound_card_cache() -> None:
    with _CACHE_LOCK:
        _CARD_CACHE.clear()
    _head_files.cache_clear()
    _head_anchor_source.cache_clear()


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True, timeout=5)
    return result.stdout.decode("utf-8")


def _raise_io_error(error: OSError) -> None:
    raise error


def _repository(spec: ProjectSpec, repo_dir: str | Path | None) -> Path:
    for section in ("verify", "goal_catalog"):
        options = spec.config.get(section)
        if not repo_dir and isinstance(options, dict):
            repo_dir = options.get("repo_path")
    if not repo_dir:
        raise ValueError("repository path is not configured")
    return Path(repo_dir).resolve()


def _bare_layout(repo: Path) -> bool:
    return (repo / "HEAD").is_file() and (repo / "objects").is_dir() and not (repo / ".git").exists()


@lru_cache(maxsize=16)
def _head_files(repo: Path, head_oid: str) -> frozenset[str]:
    # Read the resolved object, so a concurrent ref update cannot poison the cache.
    entries = _git(repo, "ls-tree", "-r", "-z", head_oid)
    # Ignore symlinks and gitlinks even if named like tests or live source files.
    return frozenset(entry.partition("\t")[2] for entry in entries.split("\0")
                     if entry.startswith(("100644 blob ", "100755 blob ")))


def _repository_files(repo: Path) -> tuple[str | None, frozenset[str]]:
    if _bare_layout(repo) or (repo / ".git").exists():
        head_oid = _git(repo, "rev-parse", "--verify", "HEAD").strip()
        return head_oid, _head_files(repo, head_oid)
    files = set()
    for base, subdirs, names in os.walk(repo, onerror=_raise_io_error):
        if ".git" in subdirs:
            subdirs.remove(".git")
        prefix = Path(base).relative_to(repo)
        files.update((prefix / name).as_posix() for name in names
                     if name != ".git" and not (repo / prefix / name).is_symlink() and (repo / prefix / name).is_file())
    return None, frozenset(files)


def _anchor_source(rel_path: str, text: str) -> str | frozenset[str]:
    """Keep searchable text or an index of qualified Python names."""
    if not rel_path.endswith(".py"):
        return text
    try:
        module = ast.parse(text, filename=rel_path)
    except SyntaxError:
        return frozenset()
    symbols = set()

    def visit(scope: ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef, prefix: str) -> None:
        for node in scope.body:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                name = prefix + node.name
                symbols.add(name)
                visit(node, name + ".")
            elif not isinstance(scope, (ast.Module, ast.ClassDef)):
                continue
            elif isinstance(node, ast.Assign):
                symbols.update(prefix + t.id for t in node.targets if isinstance(t, ast.Name))
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                symbols.add(prefix + node.target.id)

    visit(module, "")
    return frozenset(symbols)


@lru_cache(maxsize=256)
def _head_anchor_source(repo: Path, head_oid: str, rel_path: str) -> str | frozenset[str]:
    return _anchor_source(rel_path, _git(repo, "cat-file", "-p", f"{head_oid}:{rel_path}"))


def _code_anchor_checker(repo: Path, head_oid: str | None, files: frozenset[str]) -> Callable[[str], bool]:
    @lru_cache(maxsize=256)
    def source(rel_path: str) -> str | frozenset[str]:
        if head_oid is not None:
            return _head_anchor_source(repo, head_oid, rel_path)
        path = (repo / rel_path).resolve()
        if not path.is_relative_to(repo):
            return frozenset()
        return _anchor_source(rel_path, path.read_text(encoding="utf-8", errors="replace"))

    def exists(anchor: str) -> bool:
        path, _, symbol = anchor.partition(":")
        rel_path = path.removeprefix("./")
        if rel_path not in files:
            return False
        if not symbol:
            return True
        contents = source(rel_path)
        if isinstance(contents, frozenset):
            return symbol in contents
        leaf = symbol.rsplit(".", 1)[-1]
        return re.search(rf"\b{re.escape(leaf)}\b", contents) is not None

    return exists


def scan_compound_card_drift(
    spec: ProjectSpec, cards: Sequence[CompoundCard], *, repo_dir: str | Path | None = None,
) -> dict[str, Any]:
    active = [card for card in cards if card.status == "active"]
    counts = Counter(PurePosixPath(card.rel_path).parent.as_posix() for card in active)
    threshold = resolve_compound_config(spec.config)["slow_max_cards_per_dir"]
    crowded = [{"dir": directory, "count": count}
               for directory, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
               if count >= threshold]
    broken = []
    error = None
    try:
        repo = _repository(spec, repo_dir)
        head_oid, files = _repository_files(repo)
        code_anchor_exists = _code_anchor_checker(repo, head_oid, files)
        anchors = {_normalized_scope(p).rstrip("/") for card in active for p in card.applies_to_paths}
        exists = files.intersection(anchors)
        # Resolve directory anchors once per distinct anchor, across all cards.
        directories = {p for p in anchors - exists if any(name.startswith(p + "/") for name in files)}
        resolved = exists | directories
        for card in active:
            missing = [p for p in card.applies_to_paths if _normalized_scope(p).rstrip("/") not in resolved]
            guard = card.guard_test
            missing_guard = guard if guard and (not safe_guard_path(guard) or PurePosixPath(guard).as_posix() not in files) else None
            missing_anchors = [a for a in card.code_anchors if not code_anchor_exists(a)]
            if missing or missing_guard or missing_anchors:
                missing_files = [a for a in missing_anchors if a.partition(":")[0].removeprefix("./") not in files]
                broken.append({"card_id": card.card_id, "rel_path": card.rel_path, "status": "paused",
                               "missing_anchor_files": missing_files,
                               "missing_symbols": [a for a in missing_anchors if a not in missing_files],
                               "missing_paths": missing, "missing_guard_test": missing_guard,
                               "missing_code_anchors": missing_anchors})
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError, TypeError) as exc:
        error = str(exc)
    return {"broken_anchor_cards": broken, "broken_anchor_count": len(broken), "cards_per_dir": dict(counts),
            "max_cards_per_dir": max(counts.values(), default=0), "crowded_dirs": crowded, "error": error}


def load_compound_cards(
    spec: ProjectSpec, *, repo_dir: str | Path | None = None, now: float | None = None,
    require_human_summary: bool = False,
) -> dict[str, Any]:
    cfg = resolve_compound_config(spec.config)
    source = None
    oid = None
    try:
        repo = _repository(spec, repo_dir)
        solutions = cfg["solutions_dir"]
        days = cfg["card_review_days"]
        directory = repo / solutions
        if not directory.resolve().is_relative_to(repo):
            raise ValueError("solutions directory escapes the repository")
        bare_layout = _bare_layout(repo)
        tree = None
        if directory.is_dir() and not bare_layout:
            source = "worktree"
            signature = []
            for base, subdirs, names in os.walk(directory, onerror=_raise_io_error):
                if ".git" in subdirs:
                    subdirs.remove(".git")
                for name in names:
                    path = Path(base) / name
                    if name.endswith(".md") and not path.is_symlink() and path.is_file():
                        stat = path.stat()
                        signature.append((path.relative_to(directory).as_posix(), stat.st_mtime_ns, stat.st_size))
            signature.sort()
            key = (str(directory), tuple(signature), days, require_human_summary)
        else:
            source = "git"
            tree = _git(repo, "rev-parse", "--verify", "HEAD^{tree}").strip()
            tree_ref = tree if solutions == "." else f"{tree}:{solutions}"
            oid = _git(repo, "rev-parse", "--verify", tree_ref).strip()
            key = (str(repo), solutions, oid, days, require_human_summary)

        mapping = read_domain_map(repo, tree, _git)
        key += (mapping.digest if mapping else None,)
        with _CACHE_LOCK:
            cached = _CARD_CACHE.get(key)
            if cached is not None:
                _CARD_CACHE.move_to_end(key)
        if cached is None:
            if oid is None:
                files = [item[0] for item in signature]
            else:
                files = sorted(p for p in _git(repo, "ls-tree", "-r", "--name-only", "-z", oid).split("\0")
                               if p.endswith(".md"))
            cards = []
            invalid = []
            for rel in files:
                raw = ((directory / rel).read_text(encoding="utf-8") if oid is None
                       else _git(repo, "cat-file", "-p", f"{oid}:{rel}"))
                card_path = (PurePosixPath(solutions) / rel).as_posix()
                card, errors = parse_compound_card_markdown(
                    raw, rel_path=card_path, default_review_days=days, require_human_summary=require_human_summary,
                )
                if card is not None and mapping:
                    try:
                        card = attribute_card(card, mapping)
                    except ValueError as exc:
                        card, errors = None, [str(exc)]
                if card is None:
                    invalid.append((card_path, tuple(errors)))
                else:
                    cards.append(card)
            cached = (tuple(cards), tuple(invalid))
            with _CACHE_LOCK:
                _CARD_CACHE[key] = cached
                if len(_CARD_CACHE) > 64:
                    _CARD_CACHE.popitem(last=False)
        loaded_cards = list(cached[0])
        missing_human = [
            {"card_id": c.card_id, "rel_path": c.rel_path, "missing_fields": c.missing_human_fields()}
            for c in loaded_cards
            if c.missing_human_fields()
        ]
        return {"cards": loaded_cards, "domain_map": mapping, "invalid_cards": [
            {"path": path, "errors": list(errors)} for path, errors in cached[1]
        ], "missing_human_summary_cards": missing_human, "source": source, "tree_oid": oid, "error": None}
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError, TypeError) as exc:
        return {"cards": [], "invalid_cards": [], "missing_human_summary_cards": [],
                "source": source, "tree_oid": None, "error": str(exc)}


def _json_size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _fit_first_lesson(lesson: dict, budget: int) -> bool:
    lesson.pop("evidence_tasks", None)
    # At most 700 characters across the two fields. Keep the shorter field intact
    # when possible, and keep a visible truncation marker on each shortened field.
    original = {k: lesson[k] for k in ("mechanism", "check")}

    marker = "..."
    marker_size = _json_size(marker)

    def shorten(cap: int) -> None:
        for k, value in original.items():
            # A short multibyte suffix can cost more than the marker, even when
            # it contains fewer than three characters.
            suffix = value[cap:]
            lesson[k] = value[:cap] + marker if _json_size(suffix) > marker_size else value

    low, high = 0, max(map(len, original.values()))
    while low < high:
        mid = (low + high + 1) // 2
        shorten(mid)
        if _json_size([lesson]) <= budget:
            low = mid
        else:
            high = mid - 1
    shorten(low)
    return _json_size([lesson]) <= budget


def _normalized_scope(path: str) -> str:
    normalized = PurePosixPath(path).as_posix()
    return normalized + "/" if path.endswith("/") else normalized


def _overlaps_scope(left: str, right: str) -> bool:
    left = left.rstrip("/")
    right = right.rstrip("/")
    return left == right or left.startswith(right + "/") or right.startswith(left + "/")


def match_compound_cards_for_task(
    cards: Sequence[CompoundCard], owned_paths: Sequence[str], *, config: dict[str, Any] | None = None,
    task_id: str = "", root_task_id: str | None = None, task_state: str = "claimed",
    matched_rubrics: Sequence[Any] = (), open_findings: Sequence[Any] = (), now: float | None = None,
    domain_map: DomainMap | None = None,
    excluded_card_ids: Collection[str] = (), guards_verified: bool = False,
    used: dict | None = None, incremental: bool = False,
) -> dict[str, Any]:
    cfg = resolve_compound_config(config)
    lessons: list[dict[str, Any]] = []
    reason = None
    if task_state in TERMINAL_TASK_STATES:
        reason = "terminal_task"
    elif not owned_paths:
        reason = "no_owned_paths"
    elif not cfg["max_injected_cards"]:
        reason = "max_injected_cards_zero"
    if reason:
        return _empty_match(reason)

    ts = time.time() if now is None else now
    known = "\n".join(str(item) for seq in (matched_rubrics, open_findings) for item in seq).casefold()
    owned = {_normalized_scope(p) for p in owned_paths if p}
    ranked = []
    hints = []
    spent = dict(used or {})
    seen = {item["check_ref"] for item in spent.values()}
    if incremental and len(spent) >= cfg["max_injected_cards"]:
        return _empty_match("session_budget")
    excluded = set(excluded_card_ids)
    for card in cards:
        if card.status != "active" or card.is_expired(ts, default_review_days=cfg["card_review_days"]):
            continue
        if incremental and (card.card_id in spent or check_ref(card) in seen):
            continue
        # A short ID embedded in a different word or path is not a card reference.
        reference = rf"(?<![\w./-]){re.escape(card.card_id.casefold())}(?![\w/-]|\.[\w-])"
        if known and (re.search(reference, known) or card.mechanism.casefold() in known):
            continue
        paths = [_normalized_scope(p) for p in card.applies_to_paths if is_narrow_compound_path(p)]
        if domain_map:
            evidence = relevance(card, owned, paths, domain_map)
            if evidence is None:
                continue
            strength, length, matched_owned_paths = evidence
        else:
            matches = [p for p in paths if any(_overlaps_scope(p, o) for o in owned)]
            if not matches:
                continue
            strength = 1 if any(p in owned for p in matches) else 2
            length = -max(map(len, matches))
            matched_owned_paths = frozenset(o for o in owned if any(_overlaps_scope(p, o) for p in matches))
        if card.card_id in excluded:
            reason = "broken_anchor"
            continue
        rank = (strength, length, -_iso_timestamp(card.verified_at), card.card_id)
        (hints if strength == 3 else ranked).append((rank, card, matched_owned_paths))

    if (ranked or hints) and cfg["holdout_pct"]:
        digest = hashlib.sha256((root_task_id or task_id).encode("utf-8")).digest()
        if int.from_bytes(digest[:4], "big") % 100 < cfg["holdout_pct"]:
            return _empty_match("holdout")

    mounts = []
    versions = {}
    ranked.sort(key=lambda item: item[0])
    remaining = list(ranked)
    selected = set()
    covered = set()
    emitted_checks = set()
    while remaining and len(lessons) < cfg["max_injected_cards"]:
        # Prefer a distinct failure mode among candidates covering a fresh path.
        index = min(range(len(remaining)), key=lambda i: (
            not (remaining[i][2] - covered), check_ref(remaining[i][1]) in emitted_checks,
        ))
        rank, card, paths = remaining.pop(index)
        ref = check_ref(card)
        if card.card_id in selected or (ref in emitted_checks and (incremental or (card.trigger and card.expected))):
            continue
        if card.card_id not in spent and len(spent) >= cfg["max_injected_cards"]:
            if not lessons:
                reason = "session_budget"
            continue
        # Re-reading a packet may show a previously charged card again.
        # Charge only new cards against the *total* bytes of this claim.
        used_elsewhere = sum(v["bytes"] for k, v in spent.items() if k != card.card_id and k not in selected)
        budget = cfg["max_injected_bytes"] - used_elsewhere
        lesson = {"id": card.card_id, "path": card.rel_path, "mechanism": card.mechanism,
                  "check": card.check, "verified_at": card.verified_at, "evidence_tasks": list(card.evidence_tasks[:3])}
        if _json_size([*lessons, lesson]) > budget:
            if lessons or incremental:
                continue
            if not _fit_first_lesson(lesson, budget):
                reason = "byte_budget"
                break
        elif card.guard_test and safe_guard_path(card.guard_test):
            guarded = {**lesson, "guard_test": card.guard_test}
            if _json_size([*lessons, guarded]) <= budget:
                lesson = guarded
        matched = sorted(paths)[:8]
        version = card.card_version or sha256_json(card.to_dict())
        # When multiple legacy cards describe one mechanism, keep their original
        # text but expose a single actionable reference to downstream consumers.
        if ref not in emitted_checks:
            check = author_check(card, version, matched, guard_verified=guards_verified and "guard_test" in lesson)
            if _json_size([*lessons, {**lesson, **check}]) <= budget:
                lesson.update(check)
            else:
                # No partial scenario or assurance when the byte budget is tight.
                minimal = {"check_ref": ref, "verification": "manual"}
                if _json_size([*lessons, {**lesson, **minimal}]) <= budget:
                    lesson.update(minimal)
            if incremental and "check_ref" not in lesson:
                continue
            emitted_checks.add(ref)
        spent[card.card_id] = {"check_ref": ref, "bytes": _json_size([lesson])}
        heading = next((line[2:].strip() for line in card.summary.splitlines() if line.startswith("# ")), "")
        mount = {"id": card.card_id, "title": card.title or heading or card.card_id, "matched_paths": matched,
                 "path": card.rel_path, "check": lesson["check"]}
        if "check_ref" in lesson and (card.trigger or "card_version" not in lesson):
            mount.update(check_ref=ref, card_version=version, verification=lesson["verification"])
        if domain_map:
            mount.update(match_basis=MATCH_KINDS[rank[0]], domain=card.domain)
        mounts.append(mount)
        versions[card.card_id] = version
        lessons.append(lesson)
        selected.add(card.card_id)
        covered.update(paths)
        reason = None
    pointers = []
    for rank, card, _ in [*ranked, *sorted(hints, key=lambda row: row[0])]:
        if incremental or len(pointers) >= cfg["max_overflow_pointers"]:
            break
        if card.card_id in selected or (card.trigger and card.expected and check_ref(card) in emitted_checks):
            continue
        mechanism = card.mechanism
        pointer = {"id": card.card_id, "path": card.rel_path,
                   "mechanism": mechanism[:77] + "..." if len(mechanism) > 80 else mechanism}
        if domain_map:
            pointer["match_basis"] = MATCH_KINDS[rank[0]]
        if _json_size([*pointers, pointer]) <= cfg["max_overflow_bytes"]:
            pointers.append(pointer)
            selected.add(card.card_id)
    return {"lessons": lessons, "mounts": mounts, "card_versions": versions, "matched_card_ids": [item["id"] for item in lessons],
            "omitted_reason": reason, "holdout": False, "total_bytes": _json_size(lessons),
            "more_cards": pointers, "more_cards_bytes": _json_size(pointers)}


def _parent_id(task: TaskRecord) -> str:
    for key in ("root_task_id", "split_from_task_id", "parent_task_id"):
        value = task.context.get(key)
        if isinstance(value, str) and value:
            return value
    return task.task_id


def _empty_match(reason: str) -> dict[str, Any]:
    return {"lessons": [], "matched_card_ids": [], "omitted_reason": reason, "holdout": reason == "holdout",
            "total_bytes": 2, "more_cards": [], "more_cards_bytes": 2}


def preview_compound_match(loaded: dict, paths: Sequence[str], config: dict, drift: dict) -> dict:
    broken = {item["card_id"] for item in drift["broken_anchor_cards"]}
    match = match_compound_cards_for_task(
        loaded["cards"], paths, config=config, domain_map=loaded.get("domain_map"),
        excluded_card_ids=broken, guards_verified=not drift["error"],
    )
    return {**match, "basis": "simulation"}


def project_task_compound_context(
    spec: ProjectSpec, task: TaskRecord, *, matched_rubrics: Sequence[Any] = (),
    open_findings: Sequence[Any] = (), repo_dir: str | Path | None = None, now: float | None = None,
    path_evidence: PathEvidence | None = None, previous_receipt: dict | None = None,
) -> dict[str, Any]:
    if not is_compound_subfeature_enabled(spec.config, "inject_author"):
        return _empty_match("disabled")
    if path_evidence is None:
        if not isinstance(task, TaskRecord) or (
            task.owned_paths != task.planned_paths and not task.context.get("released_claim_paths")
        ):
            # Legacy projections supplied a record with only owned_paths replaced.
            path_evidence = PathEvidence("plan", tuple(task.owned_paths))
        else:
            path_evidence = opening_paths(spec, task, repo_dir=repo_dir)
    if path_evidence.source not in ("opening", "plan", "candidate") or (
        path_evidence.source == "candidate" and not path_evidence.complete
    ):
        return _empty_match("unavailable_paths")
    incremental = path_evidence.source == "candidate" and previous_receipt is not None
    old = previous_receipt or {}
    session = old.get("session", {})
    held = old.get("holdout") or (old.get("first_assignment") or {}).get("holdout")
    if incremental and held:
        return _empty_match("holdout")
    # Headless launch replaces the temporary thread with the worker's session
    # and advances owner_gen on the same claim. Keep only this handoff's budget.
    generation = task.context.get("owner_gen")
    dispatching = (getattr(task, "owner_thread", None) or "").startswith(f"dispatch-{task.task_id}-")
    handoff = None
    if (dispatching or session.get("dispatch_claim")) and getattr(task, "claim_token", None):
        handoff = sha256_json(["compound-dispatch", spec.project_id, task.task_id, task.claim_token])
    same_claim = session.get("owner_gen") == generation or (
        handoff and session.get("dispatch_claim") == handoff and type(generation) is int
        and session.get("owner_gen") == generation - 1)
    used = session.get("cards", {}) if same_claim else {}
    loaded = load_compound_cards(spec, repo_dir=repo_dir, now=now)
    if held:
        result = _empty_match("holdout")
        if mapping := loaded.get("domain_map"):
            result["path_domains"] = mapping.explain(path_evidence.paths)
        return result
    drift = scan_compound_card_drift(spec, loaded["cards"], repo_dir=repo_dir)
    broken_ids = {item["card_id"] for item in drift["broken_anchor_cards"]}
    # Keep legacy guidance readable on I/O errors, without unverified test links.
    cards = loaded["cards"]
    if drift["error"]:
        if incremental:
            return _empty_match("unverified_anchors")
        cards = [replace(card, guard_test=None) for card in cards]
    result = match_compound_cards_for_task(
        cards, path_evidence.paths, config=spec.config, used=used, incremental=incremental,
        task_id=task.task_id, root_task_id=_parent_id(task),
        task_state=task.state, matched_rubrics=matched_rubrics, open_findings=open_findings, now=now,
        excluded_card_ids=broken_ids, guards_verified=not drift["error"], domain_map=loaded.get("domain_map"),
    )

    if mapping := loaded.get("domain_map"):
        result["path_domains"] = mapping.explain(path_evidence.paths)
    result["basis"] = path_evidence.source
    result["path_evidence"] = path_evidence.as_dict(include_paths=False)
    if previous_receipt is not None:
        charged = dict(used)
        refs = {card.card_id: check_ref(card) for card in cards}
        for lesson in result["lessons"]:
            cid = lesson["id"]
            charged[cid] = {"check_ref": refs[cid], "bytes": _json_size([lesson])}
        result["session"] = {"owner_gen": generation, "cards": charged}
        if dispatching and handoff:
            result["session"]["dispatch_claim"] = handoff
    return result


def project_task_compound_lessons(
    spec: ProjectSpec, task: TaskRecord, *, matched_rubrics: Sequence[Any] = (),
    open_findings: Sequence[Any] = (), repo_dir: str | Path | None = None, now: float | None = None,
) -> list[dict[str, Any]]:
    return project_task_compound_context(spec, task, matched_rubrics=matched_rubrics,
                                         open_findings=open_findings, repo_dir=repo_dir, now=now)["lessons"]
