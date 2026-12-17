from __future__ import annotations

import pytest

from untitled3000.core.paths import package_data_dir
from untitled3000.core.theme import ThemeError, find_theme, load_theme, parse_theme


def test_default_theme_loads() -> None:
    path = find_theme("untitled-dark", [package_data_dir() / "themes"])
    assert path is not None
    t = load_theme(path)
    assert t.dark
    assert t.color("background").startswith("#")
    assert t.scope("comment").italic


def test_scope_fallback_to_parent_and_default() -> None:
    t = parse_theme({"scopes": {"default": {"fg": "#111111"}, "string": {"fg": "#222222"}}})
    assert t.scope("string.doc.python").fg == "#222222"
    assert t.scope("nothing").fg == "#111111"


@pytest.mark.parametrize(
    "bad",
    [[], {"ui": {"background": "red"}}, {"scopes": {"x": "red"}}, {"scopes": {"x": {"fg": "#12"}}}],
)
def test_invalid_themes(bad: object) -> None:
    with pytest.raises(ThemeError):
        parse_theme(bad)


def test_missing_ui_colour_with_fallback() -> None:
    t = parse_theme({"ui": {}})
    assert t.color("x", "#000000") == "#000000"
    with pytest.raises(KeyError):
        t.color("x")


# -- the built-in themes ------------------------------------------------------------------------
THEMES_DIR = package_data_dir() / "themes"


def _lum(h: str) -> float:
    out = []
    for i in (1, 3, 5):
        c = int(h[i : i + 2], 16) / 255
        out.append(c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4)
    return 0.2126 * out[0] + 0.7152 * out[1] + 0.0722 * out[2]


def contrast(a: str, b: str) -> float:
    """WCAG contrast ratio of two #rrggbb colours."""
    hi, lo = sorted((_lum(a), _lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_light_theme_is_the_counterpart_of_the_dark_one() -> None:
    dark = load_theme(THEMES_DIR / "untitled-dark.jsonc")
    light = load_theme(THEMES_DIR / "untitled-light.jsonc")
    assert dark.dark and not light.dark
    assert light.name == "Untitled Light"
    assert set(dark.ui) - set(light.ui) == set()  # every key the dark theme styles
    assert set(dark.scopes) == set(light.scopes)
    for key in ("background", "chrome_background", "tab_active_background", "popup_background"):
        assert _lum(light.color(key)) > 0.7, key  # light surfaces …
        assert _lum(dark.color(key)) < 0.1, key  # … where the dark theme has dark ones
    # styles keep their role: bold / italic as in the dark theme
    for name, style in dark.scopes.items():
        assert (light.scopes[name].bold, light.scopes[name].italic) == (style.bold, style.italic)


# (text, background, minimum contrast): body text 4.5, secondary text / marks 3
READABLE = [
    ("foreground", "background", 4.5),
    ("foreground", "line_highlight", 4.5),
    ("foreground", "selection", 4.5),
    ("foreground", "selection_inactive", 4.5),
    ("selection_foreground", "selection", 4.5),
    ("selection_foreground", "selection_inactive", 4.5),
    ("selection_foreground", "additional_selection", 4.5),
    ("chrome_foreground", "chrome_background", 4.5),
    ("tab_active_foreground", "tab_active_background", 4.5),
    ("tab_inactive_foreground", "tab_inactive_background", 4.5),
    ("status_foreground", "status_background", 4.5),
    ("palette_foreground", "palette_background", 4.5),
    ("palette_foreground", "palette_selected", 4.5),
    ("palette_match", "palette_background", 4.5),
    ("popup_foreground", "popup_background", 4.5),
    ("conflict_foreground", "conflict_background", 4.5),
    ("info_foreground", "info_background", 4.5),
    ("palette_hint", "palette_background", 3.0),
    ("popup_detail", "popup_background", 3.0),
    ("gutter_foreground", "gutter_background", 3.0),
    ("git_blame", "background", 3.0),
    ("tree_ignored", "chrome_background", 3.0),
    ("diagnostic_error", "background", 3.0),
    ("diagnostic_warning", "background", 3.0),
    ("diagnostic_info", "background", 3.0),
    # the diff view's rows and word highlights carry the editor's text colours
    ("foreground", "diff_added_background", 4.5),
    ("foreground", "diff_removed_background", 4.5),
    ("foreground", "diff_added_word", 4.5),
    ("foreground", "diff_removed_word", 4.5),
    ("foreground", "diff_filler", 4.5),
    ("foreground", "diff_hunk_background", 4.5),
]


@pytest.mark.parametrize("name", ["untitled-dark", "untitled-light"])
def test_builtin_themes_are_readable(name: str) -> None:
    t = load_theme(THEMES_DIR / f"{name}.jsonc")
    low = [
        (fg, bg, round(contrast(t.color(fg), t.color(bg)), 2))
        for fg, bg, minimum in READABLE
        if contrast(t.color(fg), t.color(bg)) < minimum
    ]
    assert low == []
    bg = t.color("background")
    scopes = {s: round(contrast(st.fg, bg), 2) for s, st in t.scopes.items() if st.fg}
    assert {s: r for s, r in scopes.items() if r < 4.5} == {}


def _over(top: str, bottom: str, alpha: int) -> str:
    """``top`` at opacity ``alpha`` (0-255) over ``bottom``, as Scintilla blends indicators."""
    mixed = (
        round((int(top[i : i + 2], 16) * alpha + int(bottom[i : i + 2], 16) * (255 - alpha)) / 255)
        for i in (1, 3, 5)
    )
    return "#" + "".join(f"{c:02x}" for c in mixed)


@pytest.mark.parametrize("name", ["untitled-dark", "untitled-light"])
def test_find_matches_are_readable(name: str) -> None:
    """The current Find match is the selection with the match highlight drawn over it; its
    text is ``selection_foreground``. The other matches keep their syntax colours."""
    from untitled3000.ui.find_panel import FIND_ALPHA

    t = load_theme(THEMES_DIR / f"{name}.jsonc")
    current = _over(t.color("find_highlight"), t.color("selection"), FIND_ALPHA)
    assert contrast(t.color("selection_foreground"), current) >= 4.5, current
    other = _over(t.color("find_highlight"), t.color("background"), FIND_ALPHA)
    assert contrast(t.color("foreground"), other) >= 4.5, other
    # the current match stands apart from the others
    assert contrast(current, other) >= 1.3, (current, other)


def test_light_theme_reaches_the_terminal_and_the_markdown_preview() -> None:
    from untitled3000.core.markdown.assets import theme_vars
    from untitled3000.services.terminal.theme import LIGHT, xterm_theme

    light = load_theme(THEMES_DIR / "untitled-light.jsonc")
    xt = xterm_theme(light)
    assert xt["background"] == "#ffffff" and xt["foreground"] == "#1f2328"
    assert xt["green"] == LIGHT[2] and xt["brightWhite"] == LIGHT[15]  # the light palette
    css = theme_vars(light)
    assert css["dark"] is False
    assert css["--u3k-bg"] == "#ffffff" and css["--u3k-link"] == "#0969da"


@pytest.mark.parametrize("name", ["untitled-dark", "untitled-light"])
def test_syntax_colours_stay_readable_in_the_diff_view(name: str) -> None:
    """The diff page draws syntax colours over the added / removed rows and words."""
    t = load_theme(THEMES_DIR / f"{name}.jsonc")
    for key in (
        "diff_added_background",
        "diff_removed_background",
        "diff_added_word",
        "diff_removed_word",
    ):
        bg = t.color(key)
        low = {s: round(contrast(st.fg, bg), 2) for s, st in t.scopes.items() if st.fg}
        assert {s: r for s, r in low.items() if r < 3.0} == {}, key
