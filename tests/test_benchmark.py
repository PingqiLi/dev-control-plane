"""Honest quantitative redline tests (high-entropy logs, physical disk blocks, 500-file warm pool)."""

from __future__ import annotations

import json
import os
import runpy
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from dcp.core.contracts import StepResult

REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH_PATH = REPO_ROOT / "scripts" / "benchmark.py"


def test_honest_quantitative_efficiency_and_storage_redlines() -> None:
    # Run in an isolated child process so `ru_maxrss` reflects the benchmark itself
    # rather than cumulative peak RSS across unrelated tests in the shared pytest runner.
    env = dict(os.environ)
    src_dir = str(REPO_ROOT / "src")
    env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src_dir
    proc = subprocess.run(
        [sys.executable, str(BENCH_PATH)],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
        env=env,
    )
    m = json.loads(proc.stdout)

    assert m["event_burst_500_coalesced_to"] == 500
    assert m["event_burst_elapsed_sec"] < 5.0
    assert m["hot_sqlite_mb"] < 3.0
    assert m["cas_physical_allocated_mb"] < m["high_entropy_raw_mb"]  # real physical savings!
    assert m["concurrent_8w_errors"] == 0
    assert m["repo_500files_warm_prep_sec"] < 1.0  # Warm Worktree sub-second on 500-file repo
    assert m["ephemeral_leftover_bytes"] == 0
    assert m["releases_after_25_deploys_slots"] <= 3
    assert m["process_rss_mb"] < 150.0


def test_missing_failed_cached_or_not_reused_smoke_cannot_count_as_fast():
    smoke = runpy.run_path(str(BENCH_PATH))["_smoke"]
    step = StepResult(name="smoke", argv=("test",), exit_code=0, duration_seconds=0.01)
    result = SimpleNamespace(status="uncertain", error="checkout failed", steps=(), workspace_prep_seconds=0)
    executor = SimpleNamespace(execute=lambda *args: result, workspaces=SimpleNamespace(reused=False))
    with pytest.raises(RuntimeError, match="checkout failed"):
        smoke(executor, None, warm=False)
    result.status, result.steps = "passed", (step,)
    with pytest.raises(RuntimeError, match="pool path"):
        smoke(executor, None, warm=True)
    for bad in (replace(step, exit_code=1), replace(step, cached=True)):
        result.steps = (bad,)
        with pytest.raises(RuntimeError, match="did not pass"):
            smoke(executor, None, warm=False)


def test_linux_rss_uses_current_image_and_preserves_portable_fallback(monkeypatch):
    rss = runpy.run_path(str(BENCH_PATH))["_rss_mb"]
    status = SimpleNamespace(read_text=lambda **kw: "VmRSS: 8192 kB\nVmHWM: 16384 kB\n")
    monkeypatch.setitem(rss.__globals__, "Path", lambda path: status)
    monkeypatch.setitem(rss.__globals__, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setitem(rss.__globals__, "resource", SimpleNamespace(
        RUSAGE_SELF=0, getrusage=lambda _: SimpleNamespace(ru_maxrss=1024 * 1024)))
    assert rss() == 16

    def absent(**kwargs):
        raise FileNotFoundError("procfs unavailable")

    status.read_text = absent
    assert rss() == 1024
    monkeypatch.setitem(rss.__globals__, "sys", SimpleNamespace(platform="darwin"))
    assert rss() == 1
