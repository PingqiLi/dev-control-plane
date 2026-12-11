"""Built-in acceptance reviewer profiles and their preferred complementary families."""
from typing import Any


DEFAULT_REVIEWER_PROFILES: dict[str, dict[str, Any]] = {
    "claude_opus_high": {
        "cli": "antigravity",
        "model": "claude-opus-5-5-high",
        "effort": "high",
        "family": "claude",
        "timeout_sec": 600,
    },
    "gemini_neon_high": {
        "cli": "antigravity",
        "model": "gemini-4-neon-high",
        "effort": "high",
        "family": "gemini",
        "timeout_sec": 600,
    },
    "codex_astra_high": {
        "cli": "codex",
        "model": "gpt-6.2-astra",
        "effort": "high",
        "family": "gpt",
        "author_default": True,
        "timeout_sec": 600,
    },
}

DEFAULT_BATCH_REVIEWERS: tuple[str, ...] = ("claude_opus_high", "gemini_neon_high")

COMPLEMENTARY_FAMILIES: dict[str, tuple[str, ...]] = {
    "gemini": ("claude", "gpt"),
    "gpt": ("claude", "gemini"),
    "claude": ("gemini", "gpt"),
}
