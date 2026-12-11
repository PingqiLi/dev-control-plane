"""Parsed goal catalog nodes, groups and post-gate gaps."""
from dataclasses import dataclass
from typing import Any

from ..core.schema import sha256_json


@dataclass(frozen=True)
class GoalNode:
    node_id: str
    group_id: str
    kind: str  # "baseline" | "result" | "leaf"
    weight: int
    earned: int
    issues: tuple[int, ...]
    outcome: str
    accepted_at: str | None = None
    evidence: str | None = None
    code: str = ""
    tasks: tuple[str, ...] = ()

    @property
    def display_code(self) -> str:
        return self.code or self.node_id

    @property
    def domain_prefix(self) -> str:
        disp = self.display_code
        return disp.split("-", 1)[0].strip() if "-" in disp else disp.strip()

    @property
    def accepted(self) -> bool:
        return self.earned >= self.weight

    @property
    def remaining_weight(self) -> int:
        return max(0, self.weight - self.earned)

    @property
    def review_target_sha256(self) -> str:
        """Freeze the scored outcome and its bindings independently of catalog history."""
        return sha256_json({
            "id": self.node_id, "outcome": self.outcome, "weight": self.weight,
            "tasks": sorted(set(self.tasks)), "issues": sorted(set(self.issues)),
        })

    @property
    def bound_ref_count(self) -> int:
        refs = {f"gh-{n}" for n in self.issues} | set(self.tasks)
        return len(refs)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.node_id,
            "code": self.display_code,
            "group": self.group_id,
            "kind": self.kind,
            "weight": self.weight,
            "earned": self.earned,
            "remaining_weight": self.remaining_weight,
            "accepted": self.accepted,
            "issues": list(self.issues),
            "tasks": list(self.tasks),
            "outcome": self.outcome,
            "accepted_at": self.accepted_at,
            "evidence": self.evidence,
        }


@dataclass(frozen=True)
class GoalGroup:
    group_id: str
    name: str
    nodes: tuple[GoalNode, ...]
    code: str = ""

    @property
    def display_code(self) -> str:
        return self.code or self.group_id

    @property
    def weight(self) -> int:
        return sum(n.weight for n in self.nodes)

    @property
    def earned(self) -> int:
        return sum(n.earned for n in self.nodes)

    @property
    def active_items(self) -> int:
        return sum(1 for n in self.nodes if n.kind != "baseline")

    @property
    def accepted_items(self) -> int:
        return sum(1 for n in self.nodes if n.kind != "baseline" and n.accepted)

    def to_dict(self) -> dict[str, Any]:
        w = self.weight
        e = self.earned
        return {
            "id": self.group_id,
            "code": self.display_code,
            "name": self.name,
            "weight": w,
            "earned": e,
            "remaining_weight": max(0, w - e),
            "completion_pct": round((e / w) * 100.0, 1) if w else 0.0,
            "active_items": self.active_items,
            "accepted_items": self.accepted_items,
            "nodes": [n.to_dict() for n in self.nodes],
        }


@dataclass(frozen=True)
class PostGateGap:
    gap_id: str
    title: str
    stage: str
    issues: tuple[int, ...]
    summary: str
    code: str = ""
    tasks: tuple[str, ...] = ()

    @property
    def display_code(self) -> str:
        return self.code or self.gap_id

    @property
    def domain_prefix(self) -> str:
        disp = self.display_code
        return disp.split("-", 1)[0].strip() if "-" in disp else disp.strip()

    @property
    def bound_ref_count(self) -> int:
        refs = {f"gh-{n}" for n in self.issues} | set(self.tasks)
        return len(refs)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.gap_id,
            "code": self.display_code,
            "title": self.title,
            "stage": self.stage,
            "issues": list(self.issues),
            "tasks": list(self.tasks),
            "summary": self.summary,
        }
