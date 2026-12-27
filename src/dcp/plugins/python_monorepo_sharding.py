"""Deterministic, timing-weighted sharding for targeted Python tests."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from itertools import takewhile
from statistics import median
from typing import Any

from ..core.test_timings import FileTimings, active_file_timings, active_lane_history

Shards = tuple[tuple[str, tuple[str, ...]], ...]


def resolve_shard_file_weights(
    tests: Sequence[str],
    *,
    file_timings: Mapping[str, float] | None,
    blob_sizes: Mapping[str, int] | None,
) -> dict[str, int]:
    """Estimate unseen files on the same millisecond scale as measured files."""
    sizes = blob_sizes or {}
    timings = file_timings or {}
    known = {p: max(1, round(timings[p] * 1000)) for p in tests if p in timings}
    if not known:
        return {p: max(1, sizes.get(p, 1)) for p in tests}
    rates = [ms / sizes[p] for p, ms in known.items() if sizes.get(p, 0) > 0]
    rate = median(rates) if rates else None
    fallback = round(median(known.values()))
    for path in tests:
        if path not in known:
            size = sizes.get(path, 0)
            known[path] = max(1, round(size * rate)) if rate is not None and size > 0 else fallback
    return known


def _file_shards(family: str, ordered: Sequence[str], weights: Mapping[str, int], num_bins: int) -> Shards:
    bins: list[list[str]] = [[] for _ in range(num_bins)]
    bin_weights = [0] * num_bins
    for path in sorted(ordered, key=lambda p: (-weights[p], p)):
        idx = min(range(num_bins), key=lambda i: (bin_weights[i], len(bins[i]), i))
        bins[idx].append(path)
        bin_weights[idx] += weights[path]

    shards = sorted(tuple(sorted(b)) for b in bins if b)
    return tuple((f"{family}-shard-{i + 1}", s) for i, s in enumerate(shards))


def _retain_shards(
    family: str, tests: Sequence[str], weights: Mapping[str, int], count: int,
    *, layout_members: tuple[str, ...] = (), max_shards: int = 0,
) -> Shards:
    """Keep complete prior groups first. Only current selections can enter a new command."""
    if not (history := active_lane_history.get()):
        return ()
    selected = set(tests)
    names = tuple(f"{family}-shard-{i + 1}" for i in range(count))
    domains = {f"fast-domain-{m.split('/', 1)[1]}": m for m in layout_members if m.startswith("domains/")}
    intact = {}
    for lane in history:
        if lane.name not in names and lane.name not in domains:
            continue
        # The provider appends sorted file targets after the current pytest prefix.
        files = tuple(sorted(set(takewhile(lambda arg: arg.endswith(".py"), reversed(lane.argv)))))
        if files and selected.issuperset(files):
            intact[lane.name] = (files, lane.passed)
    if not intact:
        return ()

    # Domain names are valid only for the matching workspace members.
    if intact.keys() <= domains.keys():
        prior = tuple((name, files) for name, (files, _) in sorted(intact.items()))
        if (2 <= len(prior) <= max_shards
                and sorted(p for _, files in prior for p in files) == sorted(selected)
                and all(p.startswith(domains[name] + "/") for name, files in prior for p in files)):
            return prior
        return ()

    # For an addition with no spare bin, release an unverified group first,
    # then the least expensive group. Reserve a file for every free bin.
    def priority(name):
        files, passed = intact[name]
        return not passed, -sum(weights[p] for p in files), name

    fixed = {}
    remaining = selected.copy()
    for name in sorted(intact.keys() & set(names), key=priority):
        files, _ = intact[name]
        free = count - len(fixed) - 1
        left = len(remaining) - len(files)
        if not remaining.issuperset(files) or left < free or (not free and left):
            continue
        fixed[name] = files
        remaining.difference_update(files)
    if not fixed:
        return ()
    if remaining:
        empty = [name for name in names if name not in fixed]
        groups = _file_shards(family, sorted(remaining), weights, len(empty))
        fixed.update((name, group) for name, (_, group) in zip(empty, groups, strict=True))
    return tuple((name, fixed[name]) for name in names)


def _test_bucket_key(
    path: str,
    members_longest_first: tuple[str, ...],
    legacy_fast_longest_first: tuple[str, ...],
) -> tuple[str, str]:
    for member in members_longest_first:
        if path.startswith(member + "/"):
            return ("member", member)
    for root in legacy_fast_longest_first:
        prefix = root.rstrip("/") + "/"
        if path.startswith(prefix):
            rel = path[len(prefix) :]
            if "/" in rel:
                return ("legacy", f"{root.rstrip('/')}/{rel.split('/', 1)[0]}")
            return ("legacy", root.rstrip("/"))
    return ("other", path.split("/", 1)[0] if "/" in path else "")


def partition_targeted_fast_tests(
    tests: Sequence[str],
    *,
    threshold: int,
    max_shards: int = 3,
    layout_members: tuple[str, ...] = (),
    legacy_fast_roots: tuple[str, ...] = (),
    file_weights: Mapping[str, int] | None = None,
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Deterministically partition heavy targeted `fast` tests into balanced, cache-friendly shards.

    Returns `()` when sharding is disabled (`threshold <= 0`), `max_shards < 2`, or
    `len(tests) < threshold` (so the caller keeps the single `fast` lane unchanged).
    """
    ordered = sorted(dict.fromkeys(tests))
    if threshold <= 0 or max_shards < 2 or len(ordered) < threshold or len(ordered) < 2:
        return ()

    weights = {
        p: max(1, int(file_weights[p])) if file_weights is not None and p in file_weights else 1
        for p in ordered
    }
    num_bins = min(len(ordered), max_shards, max(2, (len(ordered) + threshold - 1) // threshold))
    retained = _retain_shards("fast", ordered, weights, num_bins,
                              layout_members=layout_members, max_shards=max_shards)
    if retained:
        return retained
    members_sorted = tuple(sorted((m.rstrip("/") for m in layout_members if m), key=len, reverse=True))
    legacy_sorted = tuple(sorted((r.rstrip("/") for r in legacy_fast_roots if r), key=len, reverse=True))

    buckets: dict[tuple[str, str], list[str]] = {}
    for path in ordered:
        bkey = _test_bucket_key(path, members_sorted, legacy_sorted)
        buckets.setdefault(bkey, []).append(path)

    # 1. Pure multi-domain fast path when domain buckets are balanced in count & weight.
    bucket_counts = [len(v) for v in buckets.values()]
    bucket_weights = [sum(weights[p] for p in v) for v in buckets.values()]
    max_bucket, min_bucket = max(bucket_counts), min(bucket_counts)
    max_bweight, min_bweight = max(bucket_weights), min(bucket_weights)
    if (
        2 <= len(buckets) <= max_shards
        and all(kind == "member" and key.startswith("domains/") for kind, key in buckets)
        and max_bweight <= 2 * min_bweight
        and (max_bucket <= threshold or (len(buckets) == max_shards and max_bucket <= 2 * min_bucket))
    ):
        return tuple(
            (f"fast-domain-{key.split('/', 1)[1]}", tuple(paths))
            for (_, key), paths in sorted(buckets.items(), key=lambda kv: kv[0][1])
        )

    # 2a. Keep whole-bucket locality if whole-bucket LPT already yields balanced shards.
    if len(buckets) >= num_bins:
        whole_bins: list[list[str]] = [[] for _ in range(num_bins)]
        whole_weights = [0] * num_bins
        for bw, bpaths in sorted(
            ((sum(weights[p] for p in v), v) for v in buckets.values()),
            key=lambda item: (-item[0], -len(item[1]), item[1][0]),
        ):
            idx = min(range(num_bins), key=lambda i: (whole_weights[i], len(whole_bins[i]), i))
            whole_bins[idx].extend(bpaths)
            whole_weights[idx] += bw
        counts = [len(b) for b in whole_bins]
        if min(counts) > 0 and max(whole_weights) * 2 <= min(whole_weights) * 3 and max(counts) * 2 <= min(counts) * 3:
            shards = sorted(tuple(sorted(b)) for b in whole_bins)
            return tuple((f"fast-shard-{i + 1}", s) for i, s in enumerate(shards))

    # 2b. Otherwise, run a single deterministic file-level LPT pass by (-weight, path).
    return _file_shards("fast", ordered, weights, num_bins)


def partition_targeted_integration_tests(
    tests: Sequence[str],
    *,
    threshold: int,
    max_shards: int = 2,
    min_seconds: float = 0.0,
    file_timings: Mapping[str, float] | None = None,
    blob_sizes: Mapping[str, int] | None = None,
) -> Shards:
    ordered = sorted(set(tests))
    if threshold <= 0 or max_shards < 2 or len(ordered) < max(2, threshold):
        return ()
    if min_seconds > 0 and file_timings and all(p in file_timings for p in ordered):
        if sum(file_timings[p] for p in ordered) < min_seconds:
            return ()
    weights = resolve_shard_file_weights(ordered, file_timings=file_timings, blob_sizes=blob_sizes)
    num_bins = min(len(ordered), max_shards, max(2, (len(ordered) + threshold - 1) // threshold))
    return (_retain_shards("integration", ordered, weights, num_bins)
            or _file_shards("integration", ordered, weights, num_bins))


def plan_targeted_shards(
    lanes: Sequence[str],
    *,
    config: Mapping[str, Any],
    fast_tests: Sequence[str],
    integration_tests: Sequence[str],
    layout_members: tuple[str, ...],
    legacy_fast_roots: tuple[str, ...],
    file_timings: FileTimings | None,
    read_sizes: Callable[[Sequence[str]], dict[str, int]],
) -> dict[str, Shards]:
    timings = active_file_timings.get() if file_timings is None else file_timings
    result = {}
    for family, tests in (("fast", fast_tests), ("integration", integration_tests)):
        threshold = config.get(f"targeted_{family}_shard_threshold", 0)
        limit = config.get(f"max_targeted_{family}_shards", 3 if family == "fast" else 2)
        if family not in lanes or threshold <= 0 or limit < 2 or len(tests) < max(2, threshold):
            continue
        measured = (timings or {}).get(family, {})
        sizes = {} if all(p in measured for p in tests) else read_sizes(tests)
        if family == "fast":
            shards = partition_targeted_fast_tests(
                tests, threshold=threshold, max_shards=limit,
                layout_members=layout_members, legacy_fast_roots=legacy_fast_roots,
                file_weights=resolve_shard_file_weights(tests, file_timings=measured, blob_sizes=sizes),
            )
        else:
            shards = partition_targeted_integration_tests(
                tests, threshold=threshold, max_shards=limit,
                min_seconds=config.get("targeted_integration_shard_min_seconds", 0.0),
                file_timings=measured, blob_sizes=sizes,
            )
        if shards:
            result[family] = shards
    return result
