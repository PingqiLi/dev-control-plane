"""WCAG 2 relative luminance of shipped badge colors after sRGB alpha composition."""
import re

import pytest

from dcp.server.ui import UI_CSS


def declarations(selector):
    block = re.search(r"(?:^|\n)\s*" + re.escape(selector) + r"\s*\{([^{}]*)\}", UI_CSS)[1]
    return {k.strip(): v.strip() for k, v in re.findall(r"([\w-]+)\s*:\s*([^;]+);", block)}


def color(value, theme):
    if value.startswith("var("):
        return color(theme[value[4:-1]], theme)
    if value.startswith("#"):
        return tuple(int(value[i:i + 2], 16) / 255 for i in (1, 3, 5)) + (1,)
    if value.startswith("color-mix"):
        a, weight, b = re.fullmatch(r"color-mix\(in srgb, (var\([^)]+\)) (\d+)%, (var\([^)]+\))\)", value).groups()
        return blend(color(a, theme)[:3] + (int(weight) / 100,), color(b, theme))
    r, g, b, a = map(float, re.fullmatch(r"rgba\(([^)]+)\)", value)[1].split(","))
    return r / 255, g / 255, b / 255, a


def blend(front, back):
    assert back[3] == 1
    return tuple(front[3] * x + (1 - front[3]) * y for x, y in zip(front[:3], back[:3])) + (1,)


def luminance(rgb):
    linear = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in rgb[:3]]
    return sum(v * k for v, k in zip(linear, (0.2126, 0.7152, 0.0722)))


@pytest.mark.parametrize("theme_selector", [":root", ':root[data-theme="dark"]', ':root:not([data-theme="light"])'])
@pytest.mark.parametrize("badge", [
    ".st-pending", ".st-ready", ".st-claimed", ".st-verifying", ".st-awaiting", ".st-done",
    ".st-blocked", ".st-escalated", ".st-op-failed", ".st-op-cancelled", ".st-op-uncertain",
    ".arb-pill-major", ".arb-pill-blocker", ".opt-rec", ".attention-source-pill.is-acceptance",
    ".attention-source-pill.is-session", ".chip-source",
    ".badge.chip-go", ".badge.chip-preland", ".chip-rework", ".detail-a2a-card .badge-warning",
])
def test_composited_badge_contrast(theme_selector, badge):
    theme = {**declarations(":root"), **declarations(theme_selector)}
    selector = next(rule.strip() for rule in re.findall(r"^([^{}\n]+)\s*\{", UI_CSS, re.M)
                    if badge in rule.strip().split(", "))
    style = declarations(selector)
    surfaces = [".task-card", ".task-card:hover", ".task-card.is-selected", ".kanban-card", ".kanban-card-waiting",
                ".kanban-col", 'body[data-inspector-open="1"] .inspector-pane']
    if theme_selector == ':root[data-theme="dark"]':
        surfaces.append(':root[data-theme="dark"] .kanban-col')
    surfaces.extend([".attention-item", ".option-card", ".decision-q", ".option-card.is-selected"])
    for surface in surfaces:
        # The selected option is translucent over its fieldset.
        base = blend(color(declarations(surface)["background"], theme), color(theme["--surface"], theme))
        background = blend(color(style["background"], theme), base)
        foreground = blend(color(style["color"], theme), background)
        low, high = sorted((luminance(foreground), luminance(background)))
        ratio = (high + 0.05) / (low + 0.05)
        assert ratio >= 4.5, (theme_selector, badge, surface, ratio)
