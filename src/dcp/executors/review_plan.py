"""Slot assignments and execution budgets for an existing candidate review."""
from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, replace


_FOCUS = {
    "entrypoint_contract": "Trace each hard acceptance criterion from a real entrypoint through the runtime call chain. Check configuration and wiring.",
    "failure_recovery": "Try counterexamples, symmetric environments, and downstream consumers. Inspect partial failure, retries, rollback and recovery.",
}


@dataclass(frozen=True)
class FirstPassPlan:
    """A primary slot owns the focus, including when a standby fills it."""

    primaries: tuple[str, ...]
    worker_limit: int

    @classmethod
    def for_candidate(cls, cfg, packet, first_round, reviewers, workers):
        if (cfg.get("parallel_first_pass") is True and packet.get("high_risk") is True
                and packet.get("review_profile") == "code_strict" and first_round):
            return cls(tuple(p.profile_id for p in reviewers), workers)
        return None

    def roles(self, origin):
        if len(self.primaries) == 1:
            return tuple(_FOCUS)
        return (tuple(_FOCUS)[self.primaries.index(origin) % len(_FOCUS)],)

    def prompt(self, origin, base):
        focus = "\n".join(f"- {role}: {_FOCUS[role]}" for role in self.roles(origin))
        return f"{base}\n\nIndependent first-round focus (retain all mandatory review rules)\n{focus}"

    def summarize(self, runs):
        slots = []
        successful = set()
        for run in runs:
            profile = run["profile"]["id"]
            origin = run.get("failover_for") or profile
            if run["ok"]:
                successful.add(origin)
            attempts = run.get("first_pass_attempts", 1)
            slots.append({"profile": profile, "origin": origin, "roles": list(self.roles(origin)),
                          "calls": attempts if type(attempts) is int and attempts >= 0 else 1,
                          "ok": run["ok"], "elapsed_s": run.get("elapsed_s")})
        reasons = []
        if not self.primaries:
            reasons.append("no_reviewer")
        elif len(self.primaries) == 1:
            reasons.append("single_reviewer")
        elif self.worker_limit == 1:
            reasons.append("worker_limit")
        if set(self.primaries) - successful:
            reasons.append("incomplete_roles")
        return {"slots": slots, "calls": sum(slot["calls"] for slot in slots), "degraded_reasons": reasons,
                "short_circuited": False}


def merge_first_pass_findings(result):
    """Keep one defect per existing stable ID, retaining original reports in reviewer_runs."""
    unique = {}
    severity = {"minor": 0, "major": 1, "blocker": 2}
    for item in result["findings"]:
        fid = item["finding_id"]
        previous = unique.get(fid)
        if not previous:
            unique[fid] = {**item, "sources": [item["source"]]}
            continue
        sources = list(dict.fromkeys([*previous["sources"], item["source"]]))
        strongest = max((previous, item), key=lambda f: (severity.get(f["severity"], -1), f["confidence"]))
        unique[fid] = {**strongest, "sources": sources}
    result["findings"] = list(unique.values())
    for level in ("blocker", "major"):
        result[level + "_count"] = sum(f["severity"] == level for f in unique.values())


def attempt_profile(profile, timeout_cap, deadline):
    timeout = profile.timeout_sec
    overridden = getattr(profile, "timeout_override", False)
    if timeout_cap is not None and math.isfinite(timeout_cap) and timeout_cap > 0:
        timeout = max(1, math.ceil(timeout_cap))
        overridden = True
    if deadline is not None and math.isfinite(deadline):
        timeout = min(timeout, max(1, math.ceil(deadline - time.monotonic())))
    if timeout == profile.timeout_sec and overridden == getattr(profile, "timeout_override", False):
        return profile
    return replace(profile, timeout_sec=timeout, timeout_override=overridden)


class DeadlineCancelEvent(threading.Event):
    """Cancel event that fires when either a parent event is set or a monotonic deadline expires."""

    def __init__(self, parent: threading.Event | None, deadline: float):
        super().__init__()
        self._parent = parent
        self._deadline = deadline

    @property
    def deadline_expired(self) -> bool:
        return time.monotonic() >= self._deadline

    def is_set(self) -> bool:
        return (self._parent is not None and self._parent.is_set()) or time.monotonic() >= self._deadline

    def wait(self, timeout: float | None = None) -> bool:
        remaining = max(0.0, self._deadline - time.monotonic())
        wait_for = remaining if timeout is None else min(timeout, remaining)
        if self._parent is not None:
            self._parent.wait(wait_for)
        elif wait_for > 0:
            super().wait(wait_for)
        return self.is_set()
