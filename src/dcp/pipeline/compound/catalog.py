"""Compact live solution-card catalog and in-task rework compounding helpers."""
from __future__ import annotations

from pathlib import Path, PurePosixPath
import time
from typing import Any

from dcp.core.projects import (
    ProjectSpec,
    is_compound_subfeature_enabled,
    resolve_compound_config,
    resolve_compound_summary_language,
)
from .cards import CompoundCard, _iso_timestamp, load_compound_cards, scan_compound_card_drift

DEFAULT_CATALOG_MAX_CARDS = 30
DEFAULT_CATALOG_MAX_BYTES = 4096
_SUMMARY_MAX_CHARS = 140


def _card_area(card: CompoundCard, solutions_dir: str) -> str:
    if card.domain:
        return card.domain
    rel = PurePosixPath(card.rel_path)
    root = PurePosixPath(solutions_dir.strip("/"))
    try:
        inside = rel.relative_to(root)
    except ValueError:
        inside = rel
    if len(inside.parts) >= 2:
        return inside.parts[0]
    return ""


def _one_line(text: str, *, cap: int = _SUMMARY_MAX_CHARS) -> str:
    compact = " ".join(text.split())
    if len(compact) <= cap:
        return compact
    return compact[: cap - 3].rstrip() + "..."


def format_solution_catalog_entry(card: CompoundCard, *, solutions_dir: str = "docs/solutions") -> str:
    """Format one active solution card as a scannable single-line index entry."""
    area = _card_area(card, solutions_dir)
    raw_summary = (card.title or "").strip() or (card.plain_summary or "").strip() or card.mechanism
    summary = _one_line(raw_summary)
    prefix = f"[{area}] " if area else ""
    return f"{prefix}{summary} -> {card.rel_path}"


def build_solution_catalog(
    spec: ProjectSpec,
    *,
    repo_dir: str | Path | None = None,
    now: float | None = None,
    max_cards: int = DEFAULT_CATALOG_MAX_CARDS,
    max_bytes: int = DEFAULT_CATALOG_MAX_BYTES,
) -> list[str]:
    """Return a bounded, anchor-verified 1-line-per-card index of active solution cards."""
    if max_cards <= 0 or max_bytes <= 0:
        return []
    ts = time.time() if now is None else now
    cfg = resolve_compound_config(spec.config)
    loaded = load_compound_cards(spec, repo_dir=repo_dir, now=ts)
    if loaded.get("error"):
        return []
    drift = scan_compound_card_drift(spec, loaded["cards"], repo_dir=repo_dir)
    broken_ids = {item["card_id"] for item in drift.get("broken_anchor_cards") or ()}
    active = [
        card for card in loaded["cards"]
        if card.status == "active"
        and card.card_id not in broken_ids
        and not card.is_expired(ts, default_review_days=cfg["card_review_days"])
    ]
    active.sort(key=lambda card: (-_iso_timestamp(card.verified_at), card.card_id))
    lines: list[str] = []
    used_bytes = 0
    solutions_dir = cfg["solutions_dir"]
    for card in active:
        if len(lines) >= max_cards:
            break
        entry = format_solution_catalog_entry(card, solutions_dir=solutions_dir)
        entry_bytes = len(entry.encode("utf-8")) + 1
        if used_bytes + entry_bytes > max_bytes:
            break
        lines.append(entry)
        used_bytes += entry_bytes
    return lines


def compound_review_config(config: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return minimal compound settings needed by review workers when inject_review is active."""
    if not isinstance(config, dict) or not is_compound_subfeature_enabled(config, "inject_review"):
        return None
    cfg = resolve_compound_config(config)
    return {
        "enabled": True,
        "inject_review": True,
        "solutions_dir": cfg["solutions_dir"],
        "card_review_days": cfg["card_review_days"],
    }


def load_reviewer_solution_catalog(
    config: dict[str, Any] | None,
    workdir: str | Path | None,
    *,
    now: float | None = None,
    max_cards: int = DEFAULT_CATALOG_MAX_CARDS,
    max_bytes: int = DEFAULT_CATALOG_MAX_BYTES,
) -> list[str]:
    """Load the active solution catalog for a reviewer checkout when inject_review is enabled."""
    if not isinstance(config, dict) or workdir is None or not is_compound_subfeature_enabled(config, "inject_review"):
        return []
    try:
        spec = ProjectSpec(
            project_id="_review",
            provider="local",
            host="localhost",
            repository_id="_review",
            repository_slug="_review",
            default_branch="main",
            adapter="generic.v1",
            config={"compound": config.get("compound") or {}},
        )
        return build_solution_catalog(spec, repo_dir=workdir, now=now, max_cards=max_cards, max_bytes=max_bytes)
    except Exception:
        return []


def build_rework_compound_prompt(config: dict[str, Any] | None) -> str:
    """Concise in-task self-compounding guidance attached when a task enters rework."""
    cfg = resolve_compound_config(config)
    solutions_dir = cfg["solutions_dir"]
    lang = resolve_compound_summary_language(config)
    return (
        "修复每条 blocking/major 缺陷时，在同一提交内直接补齐覆盖原故障边界的回归测试。"
        f"若根因属于可复用的跨模块契约坑或历经 >=2 轮返工，顺手在 `{solutions_dir}/` 原地更新已有卡片或新增一张精简卡片"
        f"（含可核验的 `code_anchors`，`title`/`plain_summary` 使用 `{lang}`）随本单一起复审合入；"
        "低级笔误或一次性疏漏只补测试，不要写经验卡。"
    )
