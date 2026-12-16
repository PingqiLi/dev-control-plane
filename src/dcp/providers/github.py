"""Project-agnostic GitHub provider: bounded REST/GraphQL reads & exact-SHA merge API.

Provides authoritative, anti-spoofing GitHub observations (never trusting caller-supplied
`review_input` or `changed_files`):
- Validates immutable `repository.databaseId` to prevent cross-repo or rename spoofing.
- Paginates changed files and GraphQL review threads with explicit bounds.
- Executes exact-SHA PR merges and classifies 5xx/timeouts as `MergeOutcomeUnknown`
  so callers transition to `uncertain` instead of blindly replaying.
"""

from __future__ import annotations

import json
import os
import re
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from ..core.errors import ConflictError, UnavailableError, ValidationError
from ..core.projects import ProjectSpec
from ..core.schema import check_branch_name, check_git_sha, check_positive_int, check_repo_slug, check_safe_relpath


class MergeOutcomeUnknown(UnavailableError):
    code = "merge_outcome_unknown"


@dataclass(frozen=True)
class GitHubIssue:
    number: int
    title: str
    state: str
    body: str
    html_url: str
    labels: tuple[str, ...]
    assignees: tuple[str, ...]
    updated_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "number": self.number,
            "title": self.title,
            "state": self.state,
            "body": self.body,
            "html_url": self.html_url,
            "labels": list(self.labels),
            "assignees": list(self.assignees),
            "updated_at": self.updated_at,
        }


_PRIORITY_LABEL_MAP = {
    "p0": 10,
    "priority:p0": 10,
    "priority/p0": 10,
    "critical": 10,
    "p1": 30,
    "priority:p1": 30,
    "priority/p1": 30,
    "high": 30,
    "p2": 60,
    "priority:p2": 60,
    "priority/p2": 60,
    "medium": 60,
    "p3": 90,
    "priority:p3": 90,
    "priority/p3": 90,
    "low": 90,
}
_DEPENDS_LINE_RE = re.compile(
    r"(?im)^[\t >*-]*(?:depends[\s_-]*on|blocked[\s_-]*by|dependencies|依赖)\s*[:：]\s*(.+)$"
)
_PATHS_LINE_RE = re.compile(
    r"(?im)^[\t >*-]*(?:owned[\s_-]*paths?|paths?|scope[\s_-]*paths?|占用路径|涉及路径)\s*[:：]\s*(.+)$"
)
_PRIORITY_LINE_RE = re.compile(r"(?im)^[\t >*-]*(?:priority|优先级)\s*[:：]\s*(P)?(\d+)\b")
_ACCEPTANCE_HEADING_RE = re.compile(
    r"(?im)^(#{1,6})\s*(?:(?:fix\s+)?acceptance\s+criteria|(?:fix\s+)?acceptance|验收标准|验收条件|验收清单)\s*$"
)
_CHECKBOX_RE = re.compile(r"(?m)^[\t ]*[-*]\s*\[([ xX])\]\s+(.+)$")
_ISSUE_REF_RE = re.compile(r"(?<![0-9A-Za-z_])#(\d+)(?![0-9])")
_TASK_ID_REF_RE = re.compile(r"\b(gh-\d+|T-\d+|[a-z][a-z0-9]*(?:[-_][a-z0-9]+)+)\b")
_PLAIN_TASK_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_CLEAR_SENTINELS = frozenset({"none", "n/a", "无", "空", "-"})


def _extract_acceptance_section_text(body: str) -> str | None:
    """Return text inside the first Acceptance Criteria heading section, or None if no such heading exists."""
    m = _ACCEPTANCE_HEADING_RE.search(body)
    if not m:
        return None
    level = len(m.group(1))
    after_heading = body[m.end():]
    next_h = re.search(rf"(?m)^#{{1,{level}}}\s+\S", after_heading)
    return after_heading[: next_h.start()] if next_h else after_heading


def parse_issue_task_metadata(
    issue: GitHubIssue,
    *,
    known_task_ids: set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    """Extract deterministic TaskBoard metadata (priority, depends_on, owned_paths, AC) from a GitHub Issue."""
    body = issue.body or ""

    # 1. Priority: body explicit integer or P0-P3 label (distinguish `Priority: P2` from numeric `Priority: 2`)
    priority = 100
    for lbl in issue.labels:
        low = lbl.strip().lower()
        if low in _PRIORITY_LABEL_MAP:
            priority = min(priority, _PRIORITY_LABEL_MAP[low])
    pm = _PRIORITY_LINE_RE.search(body)
    if pm:
        has_p_prefix = bool(pm.group(1))
        raw_p = int(pm.group(2))
        if has_p_prefix and raw_p in (0, 1, 2, 3):
            priority = _PRIORITY_LABEL_MAP.get(f"p{raw_p}", 100)
        elif not has_p_prefix and 0 <= raw_p <= 10000:
            priority = raw_p

    # 2. Dependencies: `#123` -> `gh-123`, plus canonical local task IDs (`T-12`, slugs, backticked or known board IDs)
    deps: list[str] = []
    deps_explicit_clear = False
    self_id = f"gh-{issue.number}"
    known_set = known_task_ids or frozenset()
    for m in _DEPENDS_LINE_RE.finditer(body):
        seg = m.group(1).split("。", 1)[0].strip()
        if seg.lower() in _CLEAR_SENTINELS:
            deps_explicit_clear = True
            continue
        found_issue_nums = _ISSUE_REF_RE.findall(seg)
        for num in found_issue_nums:
            tid = f"gh-{int(num)}"
            if tid != self_id and tid not in deps:
                deps.append(tid)
        for token in re.split(r"[\s,;，、]+", seg):
            is_backticked = token.startswith("`") and token.endswith("`") and len(token) > 2
            tok = token.strip("`[]()")
            if not tok or tok.lower() in _CLEAR_SENTINELS:
                continue
            if tok.startswith("#") and tok[1:].isdigit():
                tid = f"gh-{int(tok[1:])}"
            elif tok in known_set or _TASK_ID_REF_RE.fullmatch(tok) or (is_backticked and _PLAIN_TASK_TOKEN_RE.fullmatch(tok)):
                tid = tok
            else:
                continue
            if tid != self_id and tid not in deps:
                deps.append(tid)

    # 3. Owned paths: comma/space-separated relative paths (validated safely)
    paths: list[str] = []
    paths_explicit_clear = False
    for m in _PATHS_LINE_RE.finditer(body):
        seg = m.group(1).strip()
        if seg.lower() in _CLEAR_SENTINELS:
            paths_explicit_clear = True
            continue
        for raw_token in re.split(r"[\s,;，、]+", seg):
            tok = raw_token.strip("`'\"()[]")
            if not tok or tok.lower() in _CLEAR_SENTINELS:
                continue
            try:
                norm = check_safe_relpath(tok, "owned_path")
            except ValidationError:
                continue
            if norm not in paths:
                paths.append(norm)

    # 4. Acceptance criteria checkboxes (scoped to Acceptance section when a heading exists)
    ac_source = _extract_acceptance_section_text(body)
    scan_text = ac_source if ac_source is not None else body
    acceptance: list[str] = []
    checked = 0
    total_checks = 0
    for cm in _CHECKBOX_RE.finditer(scan_text):
        total_checks += 1
        mark = cm.group(1).strip().lower()
        text = cm.group(2).strip()
        if mark == "x":
            checked += 1
        if len(acceptance) < 25 and text:
            prefix = "[x] " if mark == "x" else "[ ] "
            acceptance.append((prefix + text)[:240])

    explicit_clear: list[str] = []
    if deps_explicit_clear and not deps:
        explicit_clear.append("depends_on")
    if paths_explicit_clear and not paths:
        explicit_clear.append("owned_paths")

    return {
        "priority": priority,
        "depends_on": tuple(deps),
        "owned_paths": tuple(paths),
        "acceptance": tuple(acceptance),
        "checklist_progress": {"checked": checked, "total": total_checks},
        "explicit_clear_fields": tuple(explicit_clear),
    }


@dataclass(frozen=True)
class GitHubIssuesPageResult:
    issues: tuple[GitHubIssue, ...]
    complete: bool
    all_not_modified: bool
    pages_fetched: int


@dataclass(frozen=True)
class GitHubPRSnapshot:
    repository_id: str
    pr_number: int
    state: str
    merged: bool
    head_sha: str
    base_sha: str
    base_branch: str
    changed_files: tuple[str, ...]
    review_threads: tuple[dict[str, Any], ...]
    reviews: tuple[dict[str, Any], ...]
    comments: tuple[dict[str, Any], ...]
    complete: bool = True
    merge_commit_sha: str | None = None
    author_login: str | None = None


def validate_pr_target(
    pr: GitHubPRSnapshot, target_branch: str, head_sha: str, expected_base_sha: str | None = None,
) -> None:
    if pr.base_branch != target_branch:
        raise ConflictError(f"pull request target branch mismatch: expected {target_branch}, actual {pr.base_branch}")
    if pr.head_sha != head_sha:
        raise ConflictError(f"pull request head mismatch: expected {head_sha}, actual {pr.head_sha}")
    if expected_base_sha is not None and pr.base_sha != expected_base_sha:
        raise ConflictError(f"pull request base SHA mismatch: expected {expected_base_sha}, actual {pr.base_sha}")


_GRAPHQL_PR_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    databaseId
    pullRequest(number: $number) {
      state merged
      author { login }
      baseRefName
      baseRefOid
      headRefOid
      mergeCommit { oid }
      reviews(last: 50) {
        pageInfo { hasPreviousPage hasNextPage }
        totalCount
        nodes { id state body submittedAt author { login } commit { oid } }
      }
      comments(last: 50) {
        pageInfo { hasPreviousPage hasNextPage }
        totalCount
        nodes { id body createdAt author { login } }
      }
      reviewThreads(first: 100) {
        pageInfo { hasNextPage }
        nodes {
          id isResolved path
          comments(first: 20) {
            pageInfo { hasNextPage }
            totalCount
            nodes { id body createdAt author { login } commit { oid } }
          }
        }
      }
    }
  }
}
"""


def _resolve_github_token(explicit_token: str | None = None) -> str | None:
    if explicit_token and explicit_token.strip():
        return explicit_token.strip()
    for env_key in ("GITHUB_TOKEN", "GH_TOKEN"):
        val = (os.environ.get(env_key) or "").strip()
        if val:
            return val
    return None


def _default_gh_exec(args: list[str], *, input_text: str | None = None, timeout: float = 30.0) -> Any:
    try:
        proc = subprocess.run(
            ["gh", *args],
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise UnavailableError(
            "gh CLI is not installed and neither GITHUB_TOKEN nor GH_TOKEN is configured",
            error_kind="client_permanent",
            retryable=False,
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise UnavailableError(
            f"gh command timed out: {exc}",
            error_kind="network_timeout",
            retryable=True,
        ) from exc
    if proc.returncode != 0:
        err_text = proc.stderr.strip()[:300]
        low = err_text.lower()
        m_http = re.search(r"\bhttp\s+(\d{3})\b", low)
        parsed_code = int(m_http.group(1)) if m_http else None
        if "rate limit" in low or parsed_code == 429:
            kind, retryable, code = "rate_limit", True, 429
        elif parsed_code in (401, 404, 405, 409, 410, 422) or "not found" in low:
            kind, retryable, code = "client_permanent", False, parsed_code or 404
        elif parsed_code == 403:
            kind, retryable, code = "client_permanent", False, 403
        elif parsed_code in (500, 502, 503, 504):
            kind, retryable, code = "server_error", True, parsed_code
        else:
            kind, retryable, code = "transient", True, parsed_code
        raise UnavailableError(f"gh api error ({proc.returncode}): {err_text}", http_status_code=code, error_kind=kind, retryable=retryable)
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise UnavailableError(f"gh returned malformed JSON: {exc}", error_kind="server_error", retryable=True) from exc


_TRANSIENT_HTTP_STATUSES = frozenset({502, 503, 504})
_DEFAULT_RETRY_BACKOFFS: tuple[float, ...] = (0.5, 1.5)


class _HttpGitHubTransport:
    """Zero-dependency stdlib HTTPS GitHub REST/GraphQL client with ETag 304 caching & rate-limit tracking."""

    def __init__(
        self,
        *,
        token: str | None = None,
        api_base: str = "https://api.github.com",
        opener: Callable[..., Any] | None = None,
        max_etag_entries: int = 128,
        max_retries: int = 2,
        retry_backoffs: tuple[float, ...] = _DEFAULT_RETRY_BACKOFFS,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self._explicit_token = token
        self.api_base = api_base.rstrip("/")
        self._opener = opener or urllib.request.urlopen
        self._max_etag_entries = max(8, max_etag_entries)
        self._max_retries = max(0, int(max_retries))
        self._retry_backoffs = tuple(float(x) for x in retry_backoffs)
        self._sleep = sleep_fn or time.sleep
        self._lock = threading.Lock()
        self._etag_cache: OrderedDict[str, tuple[str, Any]] = OrderedDict()
        self._rate_limit: int | None = None
        self._rate_remaining: int | None = None
        self._rate_reset: float | None = None
        self._api_calls: int = 0
        self._etag_304_hits: int = 0
        self._last_not_modified: bool = False

    def has_token(self) -> bool:
        return _resolve_github_token(self._explicit_token) is not None

    def rate_limit_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "transport": "https" if self.has_token() else "gh",
                "limit": self._rate_limit,
                "remaining": self._rate_remaining,
                "reset_at": self._rate_reset,
                "api_calls": self._api_calls,
                "etag_304_hits": self._etag_304_hits,
                "last_not_modified": self._last_not_modified,
            }

    def can_background_poll(self, *, min_remaining: int = 200, now: float | None = None) -> bool:
        ts = time.time() if now is None else now
        with self._lock:
            if self._rate_remaining is None:
                return True
            if self._rate_remaining >= min_remaining:
                return True
            if self._rate_reset is not None and ts >= self._rate_reset:
                return True
            return False

    def _update_rate_headers(self, headers: Any) -> None:
        if headers is None:
            return
        try:
            lim = headers.get("X-RateLimit-Limit") or headers.get("x-ratelimit-limit")
            rem = headers.get("X-RateLimit-Remaining") or headers.get("x-ratelimit-remaining")
            rst = headers.get("X-RateLimit-Reset") or headers.get("x-ratelimit-reset")
        except Exception:
            return
        with self._lock:
            if lim is not None and str(lim).isdigit():
                self._rate_limit = int(lim)
            if rem is not None and str(rem).isdigit():
                self._rate_remaining = int(rem)
            if rst is not None and str(rst).isdigit():
                self._rate_reset = float(int(rst))

    def _parse_gh_api_args(
        self, args: list[str], input_text: str | None
    ) -> tuple[str, str, bytes | None]:
        if not args or args[0] != "api":
            raise UnavailableError(f"unsupported gh_exec invocation for HTTPS transport: {args[:2]}")
        method = "GET"
        endpoint = ""
        str_fields: dict[str, str] = {}
        typed_fields: dict[str, Any] = {}
        idx = 1
        while idx < len(args):
            tok = args[idx]
            if tok in ("--method", "-X") and idx + 1 < len(args):
                method = args[idx + 1].upper()
                idx += 2
            elif tok == "--input" and idx + 1 < len(args):
                idx += 2
            elif tok == "-f" and idx + 1 < len(args):
                k, _, v = args[idx + 1].partition("=")
                str_fields[k] = v
                idx += 2
            elif tok == "-F" and idx + 1 < len(args):
                k, _, v = args[idx + 1].partition("=")
                if v.isdigit():
                    typed_fields[k] = int(v)
                elif v.lower() in ("true", "false"):
                    typed_fields[k] = v.lower() == "true"
                else:
                    typed_fields[k] = v
                idx += 2
            elif not tok.startswith("-") and not endpoint:
                endpoint = tok
                idx += 1
            else:
                idx += 1

        if not endpoint:
            raise UnavailableError("missing GitHub API endpoint")

        if endpoint == "graphql":
            method = "POST"
            query_str = str_fields.pop("query", "")
            variables: dict[str, Any] = {**str_fields, **typed_fields}
            body_bytes = json.dumps({"query": query_str, "variables": variables}).encode("utf-8")
            return method, f"{self.api_base}/graphql", body_bytes

        url = endpoint if endpoint.startswith("https://") else f"{self.api_base}/{endpoint.lstrip('/')}"
        if input_text is not None:
            body_bytes = input_text.encode("utf-8")
        elif str_fields or typed_fields:
            if method == "GET":
                method = "POST"
            body_bytes = json.dumps({**str_fields, **typed_fields}).encode("utf-8")
        else:
            body_bytes = None
        return method, url, body_bytes

    def call_with_meta(
        self, args: list[str], *, input_text: str | None = None, timeout: float = 30.0
    ) -> tuple[Any, bool]:
        """Execute one GitHub API call and return `(parsed_json, was_http_304)` for this exact call."""
        token = _resolve_github_token(self._explicit_token)
        if not token:
            return _default_gh_exec(args, input_text=input_text, timeout=timeout), False

        method, url, body_bytes = self._parse_gh_api_args(args, input_text)
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "dcp",
        }
        if body_bytes is not None:
            headers["Content-Type"] = "application/json"

        cached_payload: Any = None
        use_etag = method == "GET" and body_bytes is None
        if use_etag:
            with self._lock:
                entry = self._etag_cache.get(url)
                if entry is not None:
                    etag, cached_payload = entry
                    headers["If-None-Match"] = etag
                    self._etag_cache.move_to_end(url)

        can_retry = method in ("GET", "HEAD") and body_bytes is None
        retries_allowed = self._max_retries if can_retry else 0

        def _backoff_for(attempt_idx: int) -> float:
            if not self._retry_backoffs:
                return 0.0
            return self._retry_backoffs[min(attempt_idx, len(self._retry_backoffs) - 1)]

        for attempt in range(retries_allowed + 1):
            req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
            try:
                with self._opener(req, timeout=timeout) as resp:
                    self._update_rate_headers(resp.headers)
                    raw = resp.read().decode("utf-8")
                    data = json.loads(raw) if raw.strip() else {}
                    etag_val = resp.headers.get("ETag") or resp.headers.get("etag")
                    with self._lock:
                        self._api_calls += 1
                        self._last_not_modified = False
                        if use_etag and etag_val:
                            self._etag_cache[url] = (str(etag_val), data)
                            self._etag_cache.move_to_end(url)
                            while len(self._etag_cache) > self._max_etag_entries:
                                self._etag_cache.popitem(last=False)
                    return data, False
            except urllib.error.HTTPError as exc:
                self._update_rate_headers(exc.headers)
                if exc.code == 304 and use_etag and cached_payload is not None:
                    with self._lock:
                        self._etag_304_hits += 1
                        self._last_not_modified = True
                    return cached_payload, True
                if can_retry and exc.code in _TRANSIENT_HTTP_STATUSES and attempt < retries_allowed:
                    try:
                        exc.close()
                    except Exception:
                        pass
                    self._sleep(_backoff_for(attempt))
                    continue
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", errors="replace").strip()[:300]
                except Exception:
                    detail = str(exc.reason)
                rem_hdr = None
                try:
                    rem_hdr = exc.headers.get("X-RateLimit-Remaining") or exc.headers.get("x-ratelimit-remaining")
                except Exception:
                    rem_hdr = None
                low_det = detail.lower()
                if exc.code == 429 or (exc.code == 403 and (str(rem_hdr) == "0" or "rate limit" in low_det)):
                    err_kind, retryable = "rate_limit", True
                elif exc.code in (401, 403, 404, 410, 422):
                    err_kind, retryable = "client_permanent", False
                elif exc.code >= 500:
                    err_kind, retryable = "server_error", True
                else:
                    err_kind, retryable = "transient", True
                raise UnavailableError(
                    f"GitHub HTTP {exc.code}: {detail}",
                    http_status_code=int(exc.code),
                    error_kind=err_kind,
                    retryable=retryable,
                ) from exc
            except (urllib.error.URLError, TimeoutError, ssl.SSLError, OSError) as exc:
                if can_retry and attempt < retries_allowed:
                    self._sleep(_backoff_for(attempt))
                    continue
                raise UnavailableError(
                    f"GitHub HTTPS request failed: {exc}",
                    error_kind="network_timeout",
                    retryable=True,
                ) from exc
            except json.JSONDecodeError as exc:
                raise UnavailableError(
                    f"GitHub returned malformed JSON: {exc}",
                    error_kind="server_error",
                    retryable=True,
                ) from exc
        raise UnavailableError("GitHub HTTPS request failed after retries", error_kind="network_timeout", retryable=True)

    def __call__(
        self, args: list[str], *, input_text: str | None = None, timeout: float = 30.0
    ) -> Any:
        data, _ = self.call_with_meta(args, input_text=input_text, timeout=timeout)
        return data


class GitHubProvider:
    """Bounded, anti-spoofing GitHub REST/GraphQL client (native HTTPS + ETag 304 or `gh` CLI)."""

    def __init__(
        self,
        *,
        gh_exec: Callable[..., Any] | None = None,
        token: str | None = None,
        api_base: str = "https://api.github.com",
        opener: Callable[..., Any] | None = None,
        max_file_pages: int = 10,
        max_retries: int = 2,
        retry_backoffs: tuple[float, ...] = _DEFAULT_RETRY_BACKOFFS,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self._http_transport: _HttpGitHubTransport | None = None
        if gh_exec is not None:
            self.gh_exec = gh_exec
        else:
            self._http_transport = _HttpGitHubTransport(
                token=token,
                api_base=api_base,
                opener=opener,
                max_retries=max_retries,
                retry_backoffs=retry_backoffs,
                sleep_fn=sleep_fn,
            )
            self.gh_exec = self._http_transport
        self.max_file_pages = max_file_pages

    def rate_limit_snapshot(self) -> dict[str, Any]:
        if self._http_transport is not None:
            return self._http_transport.rate_limit_snapshot()
        return {
            "transport": "custom",
            "limit": None,
            "remaining": None,
            "reset_at": None,
            "api_calls": 0,
            "etag_304_hits": 0,
            "last_not_modified": False,
        }

    def has_credentials(self) -> bool:
        if self._http_transport is not None:
            return self._http_transport.has_token()
        return True

    def can_background_poll(self, *, min_remaining: int = 200, now: float | None = None) -> bool:
        if self._http_transport is not None:
            return self._http_transport.can_background_poll(min_remaining=min_remaining, now=now)
        return True

    def fetch_pr_snapshot(self, spec: ProjectSpec, pr_number: int) -> GitHubPRSnapshot:
        check_repo_slug(spec.repository_slug, "repository_slug")
        check_positive_int(pr_number, "pr_number")
        owner, name = spec.repository_slug.split("/")

        gql = self.gh_exec(
            [
                "api",
                "graphql",
                "-f",
                f"query={_GRAPHQL_PR_QUERY}",
                "-f",
                f"owner={owner}",
                "-f",
                f"name={name}",
                "-F",
                f"number={pr_number}",
            ]
        )
        repo_data = (gql.get("data") or {}).get("repository")
        if not isinstance(repo_data, dict):
            raise UnavailableError("GitHub GraphQL response missing repository")
        db_id = str(repo_data.get("databaseId", ""))
        if spec.repository_id and spec.repository_id.isdigit() and db_id != spec.repository_id:
            raise ValidationError(
                f"repository databaseId mismatch: expected {spec.repository_id}, got {db_id}"
            )
        pr = repo_data.get("pullRequest")
        if not isinstance(pr, dict):
            raise UnavailableError(f"PR #{pr_number} not found in {spec.repository_slug}")

        head_sha = check_git_sha(pr.get("headRefOid"), "pr.headRefOid")
        base_sha = check_git_sha(pr.get("baseRefOid"), "pr.baseRefOid")
        threads_block = pr.get("reviewThreads") or {}
        thread_nodes = tuple(threads_block.get("nodes") or ())
        reviews_block = pr.get("reviews") or {}
        review_nodes = tuple(reviews_block.get("nodes") or ())
        comments_block = pr.get("comments") or {}
        comment_nodes = tuple(comments_block.get("nodes") or ())

        def _conn_truncated(block: dict[str, Any], nodes: tuple[Any, ...]) -> bool:
            pi = block.get("pageInfo") or {}
            total = block.get("totalCount")
            return bool(pi.get("hasNextPage") or pi.get("hasPreviousPage") or (isinstance(total, int) and total > len(nodes)))

        has_more_threads = _conn_truncated(threads_block, thread_nodes)
        has_more_reviews = _conn_truncated(reviews_block, review_nodes)
        has_more_comments = _conn_truncated(comments_block, comment_nodes)
        has_more_thread_comments = any(
            _conn_truncated(tc, tuple(tc.get("nodes") or ()))
            for t in thread_nodes if isinstance(t, dict) and isinstance(tc := t.get("comments"), dict)
        )

        # Bounded REST pagination for changed files
        changed: list[str] = []
        files_complete = True
        for page in range(1, self.max_file_pages + 1):
            rows = self.gh_exec(["api", f"repos/{spec.repository_slug}/pulls/{pr_number}/files?per_page=100&page={page}"])
            if not isinstance(rows, list):
                files_complete = False
                break
            for row in rows:
                fn = row.get("filename") if isinstance(row, dict) else None
                if isinstance(fn, str) and fn:
                    changed.append(fn)
            if len(rows) < 100:
                break
        else:
            files_complete = False

        return GitHubPRSnapshot(
            repository_id=db_id or spec.repository_id,
            pr_number=pr_number,
            state=str(pr.get("state", "UNKNOWN")).lower(),
            merged=bool(pr.get("merged", False)),
            head_sha=head_sha,
            base_sha=base_sha,
            base_branch=str(pr.get("baseRefName") or ""),
            merge_commit_sha=(pr.get("mergeCommit") or {}).get("oid"),
            author_login=(pr.get("author") or {}).get("login"),
            changed_files=tuple(sorted(set(changed))),
            review_threads=thread_nodes,
            reviews=review_nodes,
            comments=comment_nodes,
            complete=not (has_more_threads or has_more_reviews or has_more_comments or has_more_thread_comments) and files_complete,
        )

    def verify_commit_on_ref(self, spec: ProjectSpec, target_branch: str, commit_sha: str) -> bool:
        """Prove membership against the tip read from the exact target ref."""
        slug = check_repo_slug(spec.repository_slug, "repository_slug")
        check_branch_name(target_branch)
        check_git_sha(commit_sha, "merge_sha")
        ref = self.gh_exec(["api", f"repos/{slug}/git/ref/heads/{target_branch}"])
        if not isinstance(ref, dict) or ref.get("ref") != f"refs/heads/{target_branch}":
            return False
        obj = ref.get("object") or {}
        if obj.get("type") != "commit":
            return False
        tip = check_git_sha(obj.get("sha"), "target_ref.sha")
        if tip == commit_sha:
            return True
        comparison = self.gh_exec(["api", f"repos/{slug}/compare/{commit_sha}...{tip}"])
        return isinstance(comparison, dict) and comparison.get("status") == "ahead"

    def merge_pr_exact_sha(
        self,
        spec: ProjectSpec,
        pr_number: int,
        *,
        expected_head_sha: str,
        strategy: str = "squash",
        commit_title: str | None = None,
    ) -> dict[str, Any]:
        """Merge a GitHub PR fenced to `expected_head_sha`. Uncertain errors raise MergeOutcomeUnknown."""
        check_repo_slug(spec.repository_slug, "repository_slug")
        check_positive_int(pr_number, "pr_number")
        check_git_sha(expected_head_sha, "expected_head_sha")
        method = strategy if strategy in ("merge", "squash", "rebase") else "squash"
        payload: dict[str, Any] = {"sha": expected_head_sha, "merge_method": method}
        if commit_title:
            payload["commit_title"] = commit_title
        try:
            res = self.gh_exec(
                ["api", "--method", "PUT", f"repos/{spec.repository_slug}/pulls/{pr_number}/merge", "--input", "-"],
                input_text=json.dumps(payload),
            )
        except UnavailableError as exc:
            msg = str(exc)
            is_http_conflict = exc.http_status_code in (405, 409) or (
                exc.http_status_code is None
                and (re.search(r"\bhttp\s+(?:405|409)\b", msg, re.IGNORECASE) is not None or "Head branch was modified" in msg)
            )
            if is_http_conflict:
                raise ConflictError(f"GitHub PR merge conflict: {msg}") from exc
            raise MergeOutcomeUnknown(f"GitHub PR merge outcome unknown: {msg}") from exc

        if not isinstance(res, dict) or not res.get("merged"):
            raise ConflictError(f"GitHub PR merge did not succeed: {res}")
        return {
            "merged": True,
            "sha": str(res.get("sha", "")),
            "message": str(res.get("message", "merged")),
        }

    def discover_open_prs(self, spec: ProjectSpec, *, page: int = 1) -> list[dict[str, Any]]:
        """Periodic discovery backstop (300s schedule) for missed webhooks."""
        check_repo_slug(spec.repository_slug, "repository_slug")
        rows = self.gh_exec(
            [
                "api",
                f"repos/{spec.repository_slug}/pulls?state=open&sort=updated&direction=desc&per_page=50&page={page}",
            ]
        )
        if not isinstance(rows, list):
            raise UnavailableError("unexpected GitHub pulls discovery response")
        out: list[dict[str, Any]] = []
        for r in rows:
            if isinstance(r, dict) and isinstance(r.get("number"), int):
                out.append(
                    {
                        "pr": r["number"],
                        "head_sha": (r.get("head") or {}).get("sha"),
                        "updated_at": r.get("updated_at"),
                    }
                )
        return out

    @staticmethod
    def _parse_issue_row(row: dict[str, Any]) -> GitHubIssue:
        raw_labels = row.get("labels") or []
        labels = tuple(
            str(lbl["name"])
            for lbl in raw_labels
            if isinstance(lbl, dict) and isinstance(lbl.get("name"), str)
        )
        raw_assignees = row.get("assignees") or []
        assignees = tuple(
            str(a["login"])
            for a in raw_assignees
            if isinstance(a, dict) and isinstance(a.get("login"), str)
        )
        return GitHubIssue(
            number=int(row["number"]),
            title=str(row.get("title") or f"Issue #{row['number']}").strip(),
            state=str(row.get("state") or "open").lower(),
            body=str(row.get("body") or ""),
            html_url=str(row.get("html_url") or ""),
            labels=labels,
            assignees=assignees,
            updated_at=row.get("updated_at"),
        )

    def list_issues_snapshot(
        self,
        spec: ProjectSpec,
        *,
        state: str = "open",
        labels: tuple[str, ...] = (),
        max_pages: int = 5,
    ) -> GitHubIssuesPageResult:
        """Bounded REST listing returning exact per-call completeness & per-page 304 status."""
        check_repo_slug(spec.repository_slug, "repository_slug")
        if state not in ("open", "closed", "all"):
            raise ValidationError("issue state must be 'open', 'closed', or 'all'")
        issues: list[GitHubIssue] = []
        page_cap = max(1, min(max_pages, 20))
        pages_fetched = 0
        all_304 = True
        complete = False
        for page in range(1, page_cap + 1):
            params: dict[str, Any] = {
                "state": state,
                "sort": "updated",
                "direction": "desc",
                "per_page": 100,
                "page": page,
            }
            if labels:
                params["labels"] = ",".join(labels)
            qs = urlencode(params)
            api_args = ["api", f"repos/{spec.repository_slug}/issues?{qs}"]
            if self._http_transport is not None and self.gh_exec is self._http_transport:
                rows, was_304 = self._http_transport.call_with_meta(api_args)
            else:
                rows = self.gh_exec(api_args)
                was_304 = False
            if not isinstance(rows, list):
                raise UnavailableError("unexpected GitHub issues list response")
            pages_fetched += 1
            if not was_304:
                all_304 = False
            raw_count = len(rows)
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("number"), int):
                    continue
                # GitHub's /issues endpoint also returns PRs; skip them cleanly AFTER counting raw page size!
                if "pull_request" in row:
                    continue
                issues.append(self._parse_issue_row(row))
            if raw_count < 100:
                complete = True
                break
        return GitHubIssuesPageResult(
            issues=tuple(issues),
            complete=complete,
            all_not_modified=(pages_fetched > 0 and all_304),
            pages_fetched=pages_fetched,
        )

    def list_issues(
        self,
        spec: ProjectSpec,
        *,
        state: str = "open",
        labels: tuple[str, ...] = (),
        max_pages: int = 5,
    ) -> list[GitHubIssue]:
        """Bounded REST listing of repository issues (excluding pull requests)."""
        return list(self.list_issues_snapshot(spec, state=state, labels=labels, max_pages=max_pages).issues)

    def get_issue(self, spec: ProjectSpec, issue_number: int) -> GitHubIssue:
        check_repo_slug(spec.repository_slug, "repository_slug")
        check_positive_int(issue_number, "issue_number")
        row = self.gh_exec(["api", f"repos/{spec.repository_slug}/issues/{issue_number}"])
        if not isinstance(row, dict) or not isinstance(row.get("number"), int):
            raise UnavailableError(f"issue #{issue_number} not found in {spec.repository_slug}")
        return self._parse_issue_row(row)

    def create_issue(
        self,
        spec: ProjectSpec,
        *,
        title: str,
        body: str = "",
        labels: list[str] | tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """Create a GitHub Issue via REST POST."""
        check_repo_slug(spec.repository_slug, "repository_slug")
        clean_title = str(title or "").strip()
        if not clean_title:
            raise ValidationError("issue title must be non-empty")
        payload: dict[str, Any] = {
            "title": clean_title,
            "body": str(body or ""),
        }
        clean_labels = [str(lbl).strip() for lbl in labels if str(lbl).strip()]
        if clean_labels:
            payload["labels"] = clean_labels
        res = self.gh_exec(
            [
                "api",
                f"repos/{spec.repository_slug}/issues",
                "--method",
                "POST",
                "--input",
                "-",
            ],
            input_text=json.dumps(payload, ensure_ascii=False),
        )
        if not isinstance(res, dict) or not isinstance(res.get("number"), int) or int(res["number"]) <= 0:
            raise UnavailableError(
                "unexpected GitHub issue create response",
                error_kind="server_error",
                retryable=True,
            )
        raw_labels = res.get("labels")
        parsed_labels: list[str] = []
        if isinstance(raw_labels, list):
            parsed_labels = [
                str(lbl["name"]) if isinstance(lbl, dict) and isinstance(lbl.get("name"), str) else str(lbl)
                for lbl in raw_labels
                if (isinstance(lbl, dict) and isinstance(lbl.get("name"), str)) or isinstance(lbl, str)
            ]
        return {
            "number": int(res["number"]),
            "title": res.get("title") or clean_title,
            "body": res.get("body") if isinstance(res.get("body"), str) else payload["body"],
            "state": str(res.get("state") or "open").lower(),
            "labels": parsed_labels,
            "html_url": str(res.get("html_url") or ""),
            "updated_at": res.get("updated_at"),
        }

    def update_issue(
        self,
        spec: ProjectSpec,
        issue_number: int,
        *,
        title: str | None = None,
        body: str | None = None,
        labels: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Update a GitHub Issue's title, body, and/or labels via REST PATCH."""
        check_repo_slug(spec.repository_slug, "repository_slug")
        check_positive_int(issue_number, "issue_number")
        payload: dict[str, Any] = {}
        if title is not None:
            payload["title"] = title
        if body is not None:
            payload["body"] = body
        if labels is not None:
            payload["labels"] = [str(lbl) for lbl in labels if str(lbl).strip()]
        if not payload:
            return {"number": issue_number, "updated": False}
        res = self.gh_exec(
            [
                "api",
                "--method",
                "PATCH",
                f"repos/{spec.repository_slug}/issues/{issue_number}",
                "--input",
                "-",
            ],
            input_text=json.dumps(payload),
        )
        if not isinstance(res, dict):
            raise UnavailableError("unexpected GitHub issue update response")
        raw_labels = res.get("labels")
        parsed_labels: list[str] | None = None
        if isinstance(raw_labels, list):
            parsed_labels = [
                str(lbl["name"]) if isinstance(lbl, dict) and isinstance(lbl.get("name"), str) else str(lbl)
                for lbl in raw_labels
                if (isinstance(lbl, dict) and isinstance(lbl.get("name"), str)) or isinstance(lbl, str)
            ]
        return {
            "number": issue_number,
            "updated": True,
            "title": res.get("title"),
            "body": res.get("body"),
            "labels": parsed_labels,
            "state": res.get("state"),
            "updated_at": res.get("updated_at"),
            "html_url": res.get("html_url"),
        }

    def list_issue_comments(
        self, spec: ProjectSpec, issue_number: int, *, per_page: int = 100, page: int = 1
    ) -> list[dict[str, Any]]:
        """List one page of comments on a GitHub Issue; raises UnavailableError on unexpected non-list response."""
        check_repo_slug(spec.repository_slug, "repository_slug")
        check_positive_int(issue_number, "issue_number")
        cap = max(1, min(int(per_page), 100))
        pg = max(1, int(page))
        rows = self.gh_exec(
            ["api", f"repos/{spec.repository_slug}/issues/{issue_number}/comments?per_page={cap}&page={pg}"]
        )
        if not isinstance(rows, list):
            raise UnavailableError("unexpected GitHub issue comments response", error_kind="server_error", retryable=True)
        return [r for r in rows if isinstance(r, dict)]

    def list_issue_comments_all(
        self, spec: ProjectSpec, issue_number: int, *, max_pages: int = 50
    ) -> tuple[list[dict[str, Any]], bool]:
        """Paginate issue comments up to `max_pages` (100/page, up to 5,000), returning `(comments, pagination_complete)`."""
        all_rows: list[dict[str, Any]] = []
        cap_pages = max(1, min(int(max_pages), 50))
        complete = False
        for pg in range(1, cap_pages + 1):
            if pg == 1:
                try:
                    batch = self.list_issue_comments(spec, issue_number, per_page=100, page=1)
                except TypeError:
                    # Backwards-compatible fallback for test doubles overriding `list_issue_comments(spec, issue_number, *, per_page=...)`
                    batch = self.list_issue_comments(spec, issue_number, per_page=100)
                    all_rows.extend(batch)
                    complete = len(batch) < 100
                    break
            else:
                batch = self.list_issue_comments(spec, issue_number, per_page=100, page=pg)
            all_rows.extend(batch)
            if len(batch) < 100:
                complete = True
                break
        return all_rows, complete

    def comment_issue(self, spec: ProjectSpec, issue_number: int, body: str) -> dict[str, Any]:
        check_repo_slug(spec.repository_slug, "repository_slug")
        check_positive_int(issue_number, "issue_number")
        res = self.gh_exec(
            [
                "api",
                "--method",
                "POST",
                f"repos/{spec.repository_slug}/issues/{issue_number}/comments",
                "--input",
                "-",
            ],
            input_text=json.dumps({"body": body}),
        )
        if not isinstance(res, dict):
            raise UnavailableError("unexpected GitHub issue comment response")
        return {
            "id": res.get("id"),
            "html_url": res.get("html_url"),
        }

    def close_issue_only(self, spec: ProjectSpec, issue_number: int) -> dict[str, Any]:
        """Close a GitHub Issue via REST PATCH without posting an additional comment."""
        check_repo_slug(spec.repository_slug, "repository_slug")
        check_positive_int(issue_number, "issue_number")
        res = self.gh_exec(
            [
                "api",
                "--method",
                "PATCH",
                f"repos/{spec.repository_slug}/issues/{issue_number}",
                "--input",
                "-",
            ],
            input_text=json.dumps({"state": "closed", "state_reason": "completed"}),
        )
        if not isinstance(res, dict):
            raise UnavailableError("unexpected GitHub issue close response")
        return {
            "number": issue_number,
            "state": res.get("state", "closed"),
            "html_url": res.get("html_url"),
        }

    def close_issue(
        self,
        spec: ProjectSpec,
        issue_number: int,
        *,
        comment: str | None = None,
    ) -> dict[str, Any]:
        check_repo_slug(spec.repository_slug, "repository_slug")
        check_positive_int(issue_number, "issue_number")
        comment_res = None
        if comment:
            comment_res = self.comment_issue(spec, issue_number, comment)
        closed = self.close_issue_only(spec, issue_number)
        return {
            **closed,
            "comment": comment_res,
        }

    def fetch_issue_counts(
        self,
        spec: ProjectSpec,
        *,
        scopes: tuple[dict[str, str], ...] = (),
    ) -> dict[str, Any]:
        """Fetch exact open/closed issue totals (and optional label-scoped counts) in 1 tiny GraphQL query."""
        check_repo_slug(spec.repository_slug, "repository_slug")
        owner, name = spec.repository_slug.split("/")

        clean_scopes: list[tuple[str, str]] = []
        for idx, item in enumerate(scopes[:6]):
            if not isinstance(item, dict):
                continue
            lbl = str(item.get("label") or "").strip()
            title = str(item.get("name") or lbl).strip()[:40]
            if not lbl or len(lbl) > 64 or not re.fullmatch(r"[A-Za-z0-9:._/ -]+", lbl):
                continue
            clean_scopes.append((title, lbl))

        extra_fields: list[str] = []
        for idx, (_, lbl) in enumerate(clean_scopes):
            escaped = lbl.replace("\\", "\\\\").replace('"', '\\"')
            extra_fields.append(f's{idx}_open: issues(states: OPEN, labels: ["{escaped}"]) {{ totalCount }}')
            extra_fields.append(f's{idx}_closed: issues(states: CLOSED, labels: ["{escaped}"]) {{ totalCount }}')

        extra_block = ("\n    " + "\n    ".join(extra_fields)) if extra_fields else ""
        query = (
            "query($owner: String!, $name: String!) {\n"
            "  repository(owner: $owner, name: $name) {\n"
            "    all_open: issues(states: OPEN) { totalCount }\n"
            "    all_closed: issues(states: CLOSED) { totalCount }"
            f"{extra_block}\n"
            "  }\n"
            "}"
        )
        gql = self.gh_exec(
            [
                "api",
                "graphql",
                "-f",
                f"query={query}",
                "-f",
                f"owner={owner}",
                "-f",
                f"name={name}",
            ]
        )
        repo_data = (gql.get("data") or {}).get("repository") if isinstance(gql, dict) else None
        if not isinstance(repo_data, dict):
            raise UnavailableError("GitHub GraphQL issue count response missing repository")

        all_open = int((repo_data.get("all_open") or {}).get("totalCount", 0))
        all_closed = int((repo_data.get("all_closed") or {}).get("totalCount", 0))
        scope_results: list[dict[str, Any]] = []
        for idx, (title, lbl) in enumerate(clean_scopes):
            so = int((repo_data.get(f"s{idx}_open") or {}).get("totalCount", 0))
            sc = int((repo_data.get(f"s{idx}_closed") or {}).get("totalCount", 0))
            st = so + sc
            scope_results.append(
                {
                    "name": title,
                    "label": lbl,
                    "open": so,
                    "closed": sc,
                    "total": st,
                    "completion_pct": round((sc / st) * 100.0, 1) if st else 0.0,
                }
            )
        return {
            "open": all_open,
            "closed": all_closed,
            "total": all_open + all_closed,
            "scopes": scope_results,
            "fetched_at": time.time(),
        }
