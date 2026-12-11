"""Honest quantitative redline tests (high-entropy logs, physical disk blocks, 500-file warm pool)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

BENCH_PATH = Path(__file__).resolve().parents[1] / "scripts" / "benchmark.py"


def test_honest_quantitative_efficiency_and_storage_redlines() -> None:
    spec = importlib.util.spec_from_file_location("benchmark", BENCH_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    m = mod.run_benchmark()

    assert m["event_burst_500_coalesced_to"] == 500
    assert m["event_burst_elapsed_sec"] < 5.0
    assert m["hot_sqlite_mb"] < 3.0
    assert m["cas_physical_allocated_mb"] < m["high_entropy_raw_mb"]  # real physical savings!
    assert m["concurrent_8w_errors"] == 0
    assert m["repo_500files_warm_prep_sec"] < 1.0  # Warm Worktree sub-second on 500-file repo
    assert m["ephemeral_leftover_bytes"] == 0
    assert m["releases_after_25_deploys_slots"] <= 3
    assert m["process_rss_mb"] < 150.0
