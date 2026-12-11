"""Compare configured repository URLs without losing filesystem path case."""


def _normalize_repo_url(raw: str) -> str:
    s = str(raw or "").strip().rstrip("/")
    if s.lower().endswith(".git"):
        s = s[:-4]
    return s


def _extract_url_path_key(raw: str) -> str:
    s = _normalize_repo_url(raw)
    if not s:
        return ""
    if "://" in s:
        after_scheme = s.split("://", 1)[1]
        slash = after_scheme.find("/")
        return after_scheme[slash + 1:] if slash >= 0 else ""
    colon = s.find(":")
    slash = s.find("/")
    if colon > 0 and (slash == -1 or colon < slash) and not s.startswith(("/", ".")):
        return s[colon + 1 :].lstrip("/")
    return s.lstrip("/")


def _match_rank(url, hint):
    if url.rstrip("/") == hint.rstrip("/"):
        return 4
    if _normalize_repo_url(url) == _normalize_repo_url(hint):
        return 3
    path, wanted = _extract_url_path_key(url), _extract_url_path_key(hint)
    if path and path == wanted:
        return 2
    if path and path.casefold() == wanted.casefold():
        return 1
    return 0


def match_urls(candidates, hints, label):
    """Choose the unique best match across names, including legacy case-folded URL indexes."""
    ranks = {name: max((_match_rank(url, hint) for url in urls for hint in hints if url and hint), default=0)
             for name, urls in candidates.items()}
    best = max(ranks.values(), default=0)
    if not best:
        return None
    matches = sorted(name for name, rank in ranks.items() if rank == best)
    if len(matches) > 1:
        raise ValueError(f"ambiguous {label}: {', '.join(matches)}")
    return matches[0]
