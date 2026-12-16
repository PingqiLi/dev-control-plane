"""Resolve reviewer capabilities and route tasks across model families."""
from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core.review_policy import review_post_land_cfg
from ..core.reviewer_defaults import COMPLEMENTARY_FAMILIES, DEFAULT_REVIEWER_PROFILES
from ..harnesses.registry import HarnessRegistry as ReviewerHarnessRegistry, get_reviewer_harness_registry


def normalize_model_family(raw: str | None) -> str | None:
    """Map model name, CLI name, thread id, or commit trailer to canonical family (`claude` | `gemini` | `gpt`)."""
    s = str(raw or "").strip().lower()
    if not s:
        return None
    if any(tok in s for tok in ("claude", "opus", "sonnet", "haiku", "anthropic")):
        return "claude"
    if any(tok in s for tok in ("gemini", "neon", "hydrogen", "google", "antigravity", "agy")):
        return "gemini"
    if any(tok in s for tok in ("gpt", "codex", "astra", "openai")):
        return "gpt"
    return None


def canonical_family(name):
    """Normalize vendor aliases while preserving arbitrary declared family names."""
    key = str(name or "").strip().casefold()
    return {"openai": "gpt", "anthropic": "claude", "google": "gemini"}.get(key, key)


@dataclass(frozen=True)
class ReviewerProfile:
    profile_id: str
    cli: str  # registered ReviewerHarness name (e.g. "agy" | "codex" | custom registered harness)
    model: str
    effort: str
    timeout_sec: int = 600
    binary: str = ""
    family: str = ""
    registry: ReviewerHarnessRegistry | None = field(default=None, compare=False, repr=False)
    author_default: bool = False
    timeout_override: bool = field(default=False, compare=False, repr=False)
    include_review_style: bool = field(default=False, compare=False, repr=False)

    def resolved_family(self) -> str:
        return canonical_family(self.family) or normalize_model_family(f"{self.profile_id} {self.model} {self.cli}") or "other"

    def label(self) -> str:
        return f"{self.profile_id} ({self.cli}:{self.model} / {self.effort})"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.profile_id,
            "cli": self.cli,
            "model": self.model,
            "effort": self.effort,
            "family": self.resolved_family(),
            "timeout_sec": self.timeout_sec,
        }
        if self.author_default:
            out["author_default"] = True
        if self.binary:
            out["binary"] = self.binary
        return out

    @classmethod
    def from_dict(
        cls,
        profile_id: str,
        spec: dict[str, Any],
        *,
        registry: ReviewerHarnessRegistry | None = None,
        allow_metadata_only: bool = False,
    ) -> ReviewerProfile | None:
        if not isinstance(spec, dict):
            return None
        reg = registry if registry is not None else get_reviewer_harness_registry()
        cli = str(spec.get("harness") or spec.get("cli") or "").strip().lower()
        model = str(spec.get("model") or "").strip()
        if not cli or not model or not reg.has(cli):
            return None
        host = reg.resolve(cli)
        if not allow_metadata_only and getattr(host.headless_run, "reviewer", True) is None:
            return None
        cli = host.name
        rid = str(spec.get("id") or profile_id).strip() or str(profile_id).strip()
        effort = str(spec.get("effort") or "high").strip().lower()
        inferred = normalize_model_family(model) or normalize_model_family(cli) or normalize_model_family(rid)
        return cls(
            profile_id=rid,
            cli=cli,
            model=model,
            effort=effort,
            timeout_sec=max(30, int(spec.get("timeout_sec", 600))),
            binary=getattr(host.headless_run, "binary", ""),
            family=str(spec.get("family") or getattr(host, "family", "") or inferred or ""), registry=reg,
            author_default=spec.get("author_default") is True,
        )


def resolve_reviewer_profiles(
    project_config: dict[str, Any] | None,
    *,
    registry: ReviewerHarnessRegistry | None = None,
    allow_metadata_only: bool = False,
) -> dict[str, ReviewerProfile]:
    """Load declared reviewer profiles from project config, falling back to high-capability defaults."""
    acc_cfg = review_post_land_cfg(project_config)
    reg = registry if registry is not None else get_reviewer_harness_registry(project_config)
    merged = {**DEFAULT_REVIEWER_PROFILES, **reg.local_reviewers, **acc_cfg.get("reviewers", {})}
    out: dict[str, ReviewerProfile] = {}
    for pid, spec in merged.items():
        if not isinstance(spec, dict):
            continue
        prof = ReviewerProfile.from_dict(
            str(pid), spec, registry=reg, allow_metadata_only=allow_metadata_only,
        )
        if prof is not None:
            out[prof.profile_id] = prof
    return out


def infer_task_author_family(
    task_packet: dict[str, Any],
    *,
    workdir: Path | None = None,
    default_author_family: str = "gpt",
    profiles: dict[str, ReviewerProfile] | None = None,
    registry: ReviewerHarnessRegistry | None = None,
) -> tuple[str, str]:
    """Prefer declared model and harness families, then historical thread or commit hints."""
    ctx = task_packet.get("context") if isinstance(task_packet.get("context"), dict) else {}
    comp = ctx.get("completion_summary") if isinstance(ctx.get("completion_summary"), dict) else {}
    for key, val in (
        ("author_model", task_packet.get("author_model")),
        ("context.author_model", ctx.get("author_model")),
        ("completion_summary.author_model", comp.get("author_model")),
        ("author_harness", task_packet.get("author_harness")),
        ("context.author_harness", ctx.get("author_harness")),
        ("owner_thread", task_packet.get("owner_thread")),
        ("context.last_owner_thread", ctx.get("last_owner_thread")),
        ("context.last_owner_harness", ctx.get("last_owner_harness")),
    ):
        if not val:
            continue
        declared = ""
        if key.endswith("author_model"):
            model = str(val).strip().casefold()
            families = {p.resolved_family() for p in (profiles or {}).values() if p.model.casefold() == model}
            if not families and registry:
                for name in registry.list_harnesses():
                    host = registry.resolve(name)
                    default_model = str(getattr(host.headless_run, "model", "") or "").casefold()
                    if default_model == model and (family := registry.family_for(name)):
                        families.add(canonical_family(family))
            if len(families) == 1:
                declared = families.pop()
        elif registry and key.endswith("harness") and registry.has(val):
            host = registry.resolve(val)
            families = {p.resolved_family() for p in (profiles or {}).values() if p.cli == host.name}
            declared = registry.family_for(val) or (families.pop() if len(families) == 1 else "")
        fam = canonical_family(declared) or normalize_model_family(val)
        if fam is not None:
            return fam, f"inferred_from:{key}"

    commits = [c for c in (ctx.get("recent_commits") or []) if isinstance(c, dict)]
    head_sha = str(comp.get("commit_sha") or (commits[0].get("commit_sha") if commits else "") or "").strip()
    if workdir is not None and head_sha and len(head_sha) >= 7:
        proc = subprocess.run(
            ["git", "-C", str(workdir), "show", "-s", "--format=%an %ae %cn %ce %B", head_sha],
            stdin=subprocess.DEVNULL,
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            fam = normalize_model_family(proc.stdout)
            if fam is not None:
                return fam, f"inferred_from:git_commit:{head_sha[:10]}"

    fallback = canonical_family(default_author_family) or "gpt"
    return fallback, "default_author_family"


def infer_task_author_model(
    task_packet: dict[str, Any],
    *,
    profiles: dict[str, ReviewerProfile] | None = None,
) -> tuple[str | None, str]:
    """Prefer explicit attribution, then the configured default of an unambiguous harness."""
    ctx = task_packet.get("context") if isinstance(task_packet.get("context"), dict) else {}
    comp = ctx.get("completion_summary") if isinstance(ctx.get("completion_summary"), dict) else {}
    for key, val in (
        ("author_model", task_packet.get("author_model")),
        ("context.author_model", ctx.get("author_model")),
        ("completion_summary.author_model", comp.get("author_model")),
    ):
        s = str(val or "").strip()
        if s:
            return s.lower(), f"explicit:{key}"

    harness = str(task_packet.get("author_harness") or ctx.get("author_harness") or ctx.get("last_owner_harness") or "")
    if not harness:
        return None, "unknown"
    catalog = profiles if profiles is not None else resolve_reviewer_profiles(None)
    registry = next((p.registry for p in catalog.values() if p.registry), None)
    if registry and registry.has(harness):
        host = registry.resolve(harness)
        harness = host.name
        model = getattr(host.headless_run, "model", "")
        if model:
            return model.casefold(), f"inferred_from:{harness}_harness"
    # Use only profiles designated as author defaults for this harness.
    models = {p.model.casefold() for p in catalog.values() if p.cli == harness and p.author_default}
    if len(models) == 1:
        return models.pop(), f"inferred_from:{harness}_harness"
    return None, "unknown"


def resolve_author_model_review_prompt(
    author_model: str | None,
    prompt_map: dict[str, str] | None,
) -> tuple[str | None, str | None]:
    """Match an author model against declared custom review prompts (exact, then prefix/substring)."""
    model = str(author_model or "").strip().lower()
    if not model or not isinstance(prompt_map, dict) or not prompt_map:
        return None, None
    norm_map: dict[str, str] = {}
    for k, v in prompt_map.items():
        ks = str(k or "").strip().lower()
        vs = str(v or "").strip()
        if ks and vs:
            norm_map[ks] = vs
    if model in norm_map:
        return model, norm_map[model]
    # More specific model keys win over their prefixes.
    for key in sorted(norm_map.keys(), key=len, reverse=True):
        if key in model:
            return key, norm_map[key]
    return None, None


def select_reviewers_for_author_family(
    author_family: str,
    profiles: dict[str, ReviewerProfile],
    *,
    disabled_profiles: set[str] | tuple[str, ...] | list[str] = (),
) -> list[ReviewerProfile]:
    """Automatically pick complementary heterogeneous dual reviewers avoiding `author_family`.

    - gemini dev -> claude + gpt
    - gpt dev    -> claude + gemini
    - claude dev -> gemini + gpt
    """
    fam = canonical_family(author_family) or "gpt"
    disabled = {str(x).strip() for x in disabled_profiles if str(x).strip()}
    desired_families = COMPLEMENTARY_FAMILIES.get(fam, ("claude", "gemini"))
    chosen: list[ReviewerProfile] = []
    for target_fam in desired_families:
        for pid, prof in profiles.items():
            if pid in disabled:
                continue
            if prof.resolved_family() == target_fam:
                chosen.append(prof)
                break
    selected = {p.resolved_family() for p in chosen}
    for pid, prof in profiles.items():
        candidate = prof.resolved_family()
        if len(chosen) >= 2:
            break
        if pid not in disabled and candidate != fam and candidate not in selected:
            selected.add(candidate)
            chosen.append(prof)
    return chosen


def select_fixed_post_land_reviewers(policy, available, cooldowns):
    """Fixed post-land slots favor healthy standbys when every default is unavailable."""
    disabled = set(policy.get("disabled_reviewers") or ())
    defaults = [rid for rid in policy.get("default_reviewers", ()) if rid in available and rid not in disabled]
    chosen = [rid for rid in defaults if rid not in cooldowns]
    if not chosen:
        order = dict.fromkeys([*(policy.get("fallback_reviewers") or ()), *available])
        chosen = [rid for rid in order if rid in available and rid not in disabled and rid not in cooldowns]
        chosen = chosen[:max(1, len(defaults))]
    if not chosen:
        chosen = defaults or [rid for rid in available if rid not in disabled][:1]
    return [available[rid] for rid in chosen]
