"""Run only the offline rework acceptance scenarios and print their measured results."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
METRICS = ("caught_before_land", "formal_resubmissions", "candidate_repairs", "review_rejections",
           "review_calls", "misses", "false_blocks", "elapsed_s")


def replay():
    if importlib.util.find_spec("pytest"):
        command = [sys.executable, "-m", "pytest"]
    elif executable := shutil.which("pytest"):
        command = [executable]
    else:
        raise SystemExit("Install the project dev dependency pytest before running replay.")
    with TemporaryDirectory(prefix="dcp-replay-") as temp:
        root = Path(temp)
        output = root / "records"
        output.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("DCP_", "GIT_", "PYTEST_"))}
        env.update(REWORK_REPLAY_OUTPUT=str(output), PYTHONPATH=str(ROOT / "src"), HOME=temp,
                   PYTHONDONTWRITEBYTECODE="1", GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
        result = subprocess.run([*command, "-q", "-p", "no:cacheprovider", "--tb=short",
                                 "--basetemp", str(root / "cases"), "tests/test_rework_prevention_e2e.py",
                                 "tests/test_rework_boundary_contracts.py"], cwd=ROOT, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=300)
        if result.returncode:
            print(result.stdout, file=sys.stderr)
            raise SystemExit(result.returncode)
        rows = {p.stem: json.loads(p.read_text()) for p in sorted(output.glob("*.json"))}
    arms = {}
    for arm in ("baseline", "prevention"):
        samples = [r for r in rows.values() if r.get("arm") == arm]
        if {r["case"] for r in samples} != {"missing_entry", "recovery_residue", "clean"}:
            raise SystemExit("Incomplete paired observations")
        arms[arm] = {"candidates": len(samples), **{
            key: round(sum(r[key] for r in samples), 3) for key in METRICS
        }}
    boundaries = ("handoff", "arbitration", "real_delta", "unconfirmed_delta", "timing",
                  "late", "signoff", "parallel_review", "escalating_review")
    return {"source": "offline fixtures with deterministic reviewers", "paired": arms,
            "boundaries": {name: rows[name] for name in boundaries},
            "cases": [r for r in rows.values() if "arm" in r]}


if __name__ == "__main__":
    print(json.dumps(replay(), ensure_ascii=False, indent=2))
