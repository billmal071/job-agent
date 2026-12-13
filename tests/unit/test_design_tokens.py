"""WCAG contrast guard for the dashboard design tokens (light, dark, sidebar).

Reads tokens.css directly, so changing a colour without re-checking the pair
fails CI. Text pairs need 4.5:1, control outlines and graphics need 3:1.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

TOKENS = (
    Path(__file__).resolve().parents[2]
    / "src/job_agent/dashboard/static/css/tokens.css"
)
AA_TEXT = 4.5
AA_GRAPHIC = 3.0


def _block(css: str, selector_re: str) -> dict[str, str]:
    m = re.search(selector_re + r"\s*\{(.*?)\n\}", css, re.S)
    assert m, f"block not found: {selector_re}"
    body = re.sub(r"/\*.*?\*/", "", m.group(1), flags=re.S)
    return dict(re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", body))


def _themes() -> dict[str, dict[str, str]]:
    css = TOKENS.read_text()
    light = _block(css, r":root,\s*\[data-theme=\"light\"\]")
    dark = _block(css, r"\n\[data-theme=\"dark\"\]")
    sidebar = _block(css, r"\.sidebar,\s*\.topbar")
    return {"light": light, "dark": dark, "sidebar": sidebar}


def _lum(hex_color: str) -> float:
    h = hex_color.strip().lstrip("#")
    r, g, b = (int(h[i : i + 2], 16) / 255 for i in (0, 2, 4))

    def f(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b)


def contrast(a: str, b: str) -> float:
    hi, lo = sorted((_lum(a), _lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


SURFACES = ["--bg-page", "--bg-card", "--bg-elevated", "--bg-input"]

TEXT_PAIRS = (
    [("--text-primary", s) for s in SURFACES]
    + [("--text-secondary", s) for s in SURFACES]
    + [("--text-muted", s) for s in SURFACES]
    + [
        ("--text-primary", "--accent-soft"),
        ("--accent-fg", "--accent"),
        ("--accent-fg", "--accent-hover"),
        ("--accent-text", "--bg-card"),
        ("--accent-text", "--bg-page"),
        ("--accent-text", "--accent-soft"),
        ("--ok-text", "--ok-bg"),
        ("--ok-text", "--bg-card"),
        ("--warn-text", "--warn-bg"),
        ("--warn-text", "--bg-card"),
        ("--bad-text", "--bad-bg"),
        ("--bad-text", "--bg-card"),
        ("--score-high", "--bg-card"),
        ("--score-mid", "--bg-card"),
        ("--score-low", "--bg-card"),
        ("--score-none", "--bg-card"),
        ("--bg-card", "--text-primary"),  # toast
        ("--bg-card", "--bad-text"),  # danger button label
    ]
)
GRAPHIC_PAIRS = [
    ("--border-hover", "--bg-card"),
    ("--border-hover", "--bg-input"),
    ("--accent", "--bg-card"),
    ("--score-high", "--bg-card"),
    ("--score-mid", "--bg-card"),
    ("--score-low", "--bg-card"),
    ("--score-none", "--bg-card"),
]
SIDEBAR_PAIRS = [
    ("--sb-text", "--sb-bg"),
    ("--sb-text-secondary", "--sb-bg"),
    ("--sb-text-muted", "--sb-bg"),
    ("--sb-text-secondary", "--sb-hover"),
    ("--sb-text-muted", "--sb-hover"),
    ("--sb-active-text", "--sb-active-bg"),
    ("--sb-text-muted", "--sb-active-bg"),
]


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize(("fg", "bg"), TEXT_PAIRS)
def test_text_pairs_meet_aa(theme, fg, bg):
    t = _themes()[theme]
    ratio = contrast(t[fg], t[bg])
    assert ratio >= AA_TEXT, f"{theme}: {fg} on {bg} is {ratio:.2f}:1 (needs 4.5)"


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize(("fg", "bg"), GRAPHIC_PAIRS)
def test_graphic_pairs_meet_3_to_1(theme, fg, bg):
    t = _themes()[theme]
    ratio = contrast(t[fg], t[bg])
    assert ratio >= AA_GRAPHIC, f"{theme}: {fg} on {bg} is {ratio:.2f}:1 (needs 3)"


@pytest.mark.parametrize(("fg", "bg"), SIDEBAR_PAIRS)
def test_sidebar_pairs_meet_aa(fg, bg):
    t = _themes()["sidebar"]
    ratio = contrast(t[fg], t[bg])
    assert ratio >= AA_TEXT, f"sidebar: {fg} on {bg} is {ratio:.2f}:1 (needs 4.5)"


def test_sidebar_badge_white_on_accent():
    t = _themes()["sidebar"]
    assert contrast("#ffffff", t["--sb-accent"]) >= AA_TEXT


def test_no_text_smaller_than_12px():
    """Minimum type size is 12px (0.8rem at the 15px root)."""
    css_dir = TOKENS.parent
    small = re.compile(r"font-size:\s*(0?\.[0-7]\d*|0\.7\d*)rem")
    for path in css_dir.glob("*.css"):
        for m in small.finditer(path.read_text()):
            pytest.fail(f"{path.name}: {m.group(0)} is under 0.8rem (12px)")
    # tokens: --fs-xs is the floor and must be at least 12px at the 15px root
    root = _block(TOKENS.read_text(), r"\n:root")
    assert float(root["--fs-xs"].replace("rem", "")) * 15 >= 12


def test_no_third_party_requests_in_base_template():
    base = (TOKENS.parents[2] / "templates/base.html").read_text()
    assert "googleapis" not in base and "unpkg.com" not in base
    assert "cdn.jsdelivr" not in base
